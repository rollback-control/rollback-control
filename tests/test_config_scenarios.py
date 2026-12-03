"""
Tests for dynamic JSON/dataclass scenario configuration and CLI `--config` / `--db` execution
across all four patent scenarios (S01, S02, S14, S24).
"""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

from rollback_control.cli import main as cli_main
from rollback_control.scenarios.config import (
    S01DisputeConfig, S02ReassignmentConfig, S14CompensationConfig, S24InvalidationConfig,
    build_scenario_config, load_json_config
)
from rollback_control.scenarios.dispute_overlap import run_dispute_overlap_demo
from rollback_control.scenarios.s02_reassignment import run_s02_demo
from rollback_control.scenarios.s14_compensation import run_s14_demo
from rollback_control.scenarios.s24_stale_invalidation import run_s24_demo


class TestConfigDrivenScenarios(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_s01_custom_amount_and_final_vs_provisional_issuer_posting(self):
        # 1. With FINAL issuer posting enabled, customer-credit obligation transitions to RESOLVED
        res_final = run_dispute_overlap_demo(
            verbose=False,
            output_dir=self.temp_dir.name,
            config={
                "payment_id": "pay_custom_750",
                "original_amount": 750,
                "refund_amount": 750,
                "max_allowable_credit": 750,
                "dispute_amount": 750,
                "currency": "EUR",
                "include_final_issuer_posting": True,
                "issuer_posting_finality": "FINAL"
            }
        )
        self.assertEqual(res_final["status"], "PASSED")
        self.assertEqual(res_final["retained_overlap_exposure"], 1500)
        self.assertTrue(res_final["issuer_posting_accepted"])
        self.assertEqual(res_final["customer_credit_obligation_state"], "RESOLVED")

        # 2. With PROVISIONAL issuer posting, obligation MUST remain OPEN (Claim 14)
        res_prov = run_dispute_overlap_demo(
            verbose=False,
            output_dir=self.temp_dir.name,
            config={
                "payment_id": "pay_custom_500",
                "original_amount": 500,
                "refund_amount": 500,
                "max_allowable_credit": 500,
                "dispute_amount": 500,
                "include_final_issuer_posting": True,
                "issuer_posting_finality": "PROVISIONAL"
            }
        )
        self.assertEqual(res_prov["status"], "PASSED")
        self.assertFalse(res_prov["issuer_posting_accepted"])
        self.assertEqual(res_prov["customer_credit_obligation_state"], "OPEN")

    def test_s02_reassignment_custom_resources(self):
        res = run_s02_demo(
            verbose=False,
            output_dir=self.temp_dir.name,
            config={
                "resources": ["vm_alpha", "vm_beta", "db_gamma"],
                "destination_owner": "team_sre",
                "accountable_owner": "ops_lead_1",
                "include_reassignment_resolution": True
            }
        )
        self.assertEqual(res["status"], "PASSED")
        self.assertEqual(res["resources"], ["db_gamma", "vm_alpha", "vm_beta"])
        self.assertTrue(res["partial_witness_rejected"])
        self.assertTrue(res["premature_completion_blocked"])
        self.assertTrue(res["completion_dispatched_after_verification"])
        self.assertEqual(res["final_original_obligation_state"], "RESOLVED")

    def test_s14_and_s24_custom_balances_and_persistent_db(self):
        db_file = os.path.join(self.temp_dir.name, "s14_custom.db")
        res14 = run_s14_demo(
            verbose=False,
            output_dir=self.temp_dir.name,
            config={
                "host_id": "host_custom_99",
                "initial_version": 3,
                "initial_balance": 2000,
                "forward_delta": 300,
                "intervening_delta": -75,
                "db_path": db_file
            }
        )
        self.assertEqual(res14["status"], "PASSED")
        self.assertEqual(res14["host_final_version"], 5)
        self.assertEqual(res14["host_final_balance"], 2225)
        self.assertTrue(os.path.exists(db_file))

        res24 = run_s24_demo(
            verbose=False,
            output_dir=self.temp_dir.name,
            config={
                "host_id": "host_custom_99",
                "conflict_version": 5,
                "conflict_balance": 2225,
                "manual_recovery_delta": -300
            }
        )
        self.assertEqual(res24["status"], "PASSED")
        self.assertEqual(res24["host_final_version"], 6)
        self.assertEqual(res24["host_final_balance"], 1925)
        self.assertEqual(res24["outbox_final_state"], "STALE_BLOCKED")

    def test_config_validation_rejects_unknown_keys_and_invalid_values(self):
        with self.assertRaises(ValueError):
            build_scenario_config(S01DisputeConfig, {"nonexistent_field": 123})
        with self.assertRaises(ValueError):
            build_scenario_config(S01DisputeConfig, {"refund_amount": -10})
        with self.assertRaises(ValueError):
            build_scenario_config(S02ReassignmentConfig, {"resources": []})
        with self.assertRaises(ValueError):
            build_scenario_config(S24InvalidationConfig, {"queue_time": 60, "recovery_time": 45})

    def test_cli_demo_with_json_configs(self):
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        cfg_s01 = os.path.join(repo_root, "configs", "s01_with_issuer_posting.json")
        cfg_s02 = os.path.join(repo_root, "configs", "s02_reassignment.json")
        cfg_s14 = os.path.join(repo_root, "configs", "s14_compensation.json")
        cfg_s24 = os.path.join(repo_root, "configs", "s24_stale_invalidation.json")

        for scen, cfg in [("S01", cfg_s01), ("S02", cfg_s02), ("S14", cfg_s14), ("S24", cfg_s24)]:
            rc = cli_main(["demo", "--scenario", scen, "--mode", "mock", "--config", cfg, "--out", self.temp_dir.name])
            self.assertEqual(rc, 0, f"CLI demo failed for {scen} with {cfg}")

    def test_f1_s01_custom_idempotency_retention_sec_propagates_to_coordinator(self):
        res = run_dispute_overlap_demo(
            verbose=False,
            output_dir=self.temp_dir.name,
            config={
                "idempotency_retention_sec": 20,
                "dispatch_time": 1,
                "timeout_time": 10,
                "dispute_time": 25,
                "restart_time": 30,
                "retry_check_time": 35,
                "reconciliation_time": 40,
                "remaining_delay_bound_sec": 1.0,
                "safety_margin_sec": 1.0,
            }
        )
        self.assertEqual(res["status"], "PASSED")
        self.assertIn("RETENTION_BOUNDARY_EXCEEDED", res["retry_block_reasons"])
        self.assertIn("DISPUTE_RECONCILIATION_BLOCK", res["retry_block_reasons"])

    def test_f2_strict_boundary_type_and_identifier_validation(self):
        # bool rejected for integer fields
        with self.assertRaises(ValueError):
            build_scenario_config(S01DisputeConfig, {"refund_amount": True})
        # float rejected for integer fields
        with self.assertRaises(ValueError):
            build_scenario_config(S01DisputeConfig, {"refund_amount": 100.5})
        # string raises ValueError (never raw TypeError)
        with self.assertRaises(ValueError):
            build_scenario_config(S01DisputeConfig, {"refund_amount": "400"})
        # token_expiry <= dispatch_time rejected in S14, S02, S24
        with self.assertRaises(ValueError):
            build_scenario_config(S14CompensationConfig, {"dispatch_time": 50, "token_expiry": 50})
        with self.assertRaises(ValueError):
            build_scenario_config(S02ReassignmentConfig, {"dispatch_time": 50, "token_expiry": 40})
        with self.assertRaises(ValueError):
            build_scenario_config(S24InvalidationConfig, {"queue_time": 30, "token_expiry": 30})
        # spaces or completion wording in owner identifiers rejected cleanly at config boundary
        with self.assertRaises(ValueError):
            build_scenario_config(S14CompensationConfig, {"assigned_owner": "Alice Completed"})
        with self.assertRaises(ValueError):
            build_scenario_config(S02ReassignmentConfig, {"accountable_owner": "team done"})

    def test_f3_persistent_db_reruns_succeed_for_all_scenarios_and_close_handles(self):
        db_file = os.path.join(self.temp_dir.name, "shared_rerun.db")
        for runner, cfg in [
            (run_dispute_overlap_demo, {"db_path": db_file, "include_final_issuer_posting": True}),
            (run_s02_demo, {"db_path": db_file, "include_reassignment_resolution": True}),
            (run_s14_demo, {"db_path": db_file}),
            (run_s24_demo, {"db_path": db_file}),
        ]:
            r1 = runner(verbose=False, output_dir=self.temp_dir.name, config=cfg)
            r2 = runner(verbose=False, output_dir=self.temp_dir.name, config=cfg)
            self.assertEqual(r1["status"], "PASSED")
            self.assertEqual(r2["status"], "PASSED")
            self.assertNotEqual(r1["execution_id"], r2["execution_id"])
        # Confirm SQLite handle is closed so file can be deleted cleanly on Windows
        os.remove(db_file)
        self.assertFalse(os.path.exists(db_file))

    def test_f4_utf8_bom_json_config_loads_cleanly(self):
        bom_path = os.path.join(self.temp_dir.name, "bom_s14.json")
        with open(bom_path, "wb") as f:
            f.write(b"\xef\xbb\xbf" + json.dumps({"initial_balance": 1500, "forward_delta": 100}).encode("utf-8"))
        loaded = load_json_config(bom_path)
        self.assertEqual(loaded["initial_balance"], 1500)
        res = run_s14_demo(verbose=False, output_dir=self.temp_dir.name, config=bom_path)
        self.assertEqual(res["status"], "PASSED")
        self.assertEqual(res["host_final_balance"], 1550)

    def test_f5_cli_db_creates_missing_parent_directories(self):
        nested_db = os.path.join(self.temp_dir.name, "nested", "sub", "ledger.db")
        rc = cli_main(["demo", "--scenario", "S14", "--mode", "mock", "--db", nested_db, "--out", self.temp_dir.name])
        self.assertEqual(rc, 0)
        self.assertTrue(os.path.exists(nested_db))

    def test_f6_s01_partial_refund_with_final_issuer_posting_resolves(self):
        res = run_dispute_overlap_demo(
            verbose=False,
            output_dir=self.temp_dir.name,
            config={
                "original_amount": 400,
                "max_allowable_credit": 400,
                "refund_amount": 200,
                "dispute_amount": 200,
                "include_final_issuer_posting": True,
                "issuer_posting_finality": "FINAL",
            }
        )
        self.assertEqual(res["status"], "PASSED")
        self.assertTrue(res["issuer_posting_accepted"])
        self.assertEqual(res["customer_credit_obligation_state"], "RESOLVED")

    def test_f7_cli_errors_write_to_stderr(self):
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            rc = cli_main(["demo", "--scenario", "S99", "--mode", "mock"])
        self.assertEqual(rc, 1)
        self.assertEqual(out_buf.getvalue().strip(), "")
        self.assertIn("Unknown scenario", err_buf.getvalue())

        out_buf2, err_buf2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out_buf2), contextlib.redirect_stderr(err_buf2):
            rc2 = cli_main(["demo", "--scenario", "S14", "--mode", "mock", "--config", "does_not_exist.json"])
        self.assertEqual(rc2, 1)
        self.assertEqual(out_buf2.getvalue().strip(), "")
        self.assertIn("Error loading configuration", err_buf2.getvalue())


if __name__ == "__main__":
    unittest.main()
