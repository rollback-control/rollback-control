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
    S01DisputeConfig,
    S02ReassignmentConfig,
    S14CompensationConfig,
    S24InvalidationConfig,
    build_scenario_config,
    load_json_config,
)
from rollback_control.scenarios.dispute_overlap import run_dispute_overlap_demo
from rollback_control.scenarios.playbook_runner import run_declarative_playbook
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
        self.assertEqual(res_final["dispute_reconciliation_obligation_state"], "ACTIVE")
        # Verified FINAL issuer posting (FIG. 8 840->860) unlocks receipt-confirmed completion notice
        # while DISPUTE_MUTUAL_EXCLUSION (831) remains ACTIVE to block additional credit actions.
        self.assertTrue(res_final["completion_notification_delivered"])
        self.assertTrue(res_final["post_posting_completion_attempt"]["authorized"])
        self.assertTrue(res_final["post_posting_completion_attempt"]["delivered"])
        self.assertEqual(res_final["mock_recipient_delivery_count"], 2)
        self.assertEqual(res_final["mock_recipient_status_notice_count"], 1)
        self.assertEqual(res_final["mock_recipient_completion_notice_count"], 1)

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
        self.assertFalse(res_prov["completion_notification_delivered"])
        self.assertFalse(res_prov["post_posting_completion_attempt"]["authorized"])
        self.assertEqual(
            res_prov["post_posting_completion_attempt"]["error"],
            "BLOCKED_BY_ORIGINAL_OBLIGATION",
        )
        self.assertEqual(res_prov["mock_recipient_delivery_count"], 1)
        self.assertEqual(res_prov["mock_recipient_status_notice_count"], 1)
        self.assertEqual(res_prov["mock_recipient_completion_notice_count"], 0)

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
        defaults_cfg_dir = os.path.join(repo_root, "src", "rollback_control", "defaults", "configs")
        cfg_s01 = os.path.join(defaults_cfg_dir, "s01_with_issuer_posting.json")
        cfg_s02 = os.path.join(defaults_cfg_dir, "s02_reassignment.json")
        cfg_s14 = os.path.join(defaults_cfg_dir, "s14_compensation.json")
        cfg_s24 = os.path.join(defaults_cfg_dir, "s24_stale_invalidation.json")

        for scen, cfg in [("S01", cfg_s01), ("S02", cfg_s02), ("S14", cfg_s14), ("S24", cfg_s24)]:
            rc = cli_main(["demo", "--scenario", scen, "--mode", "mock", "--config", cfg, "--out", self.temp_dir.name])
            self.assertEqual(rc, 0, f"CLI demo failed for {scen} with {cfg}")

    def test_s02_gateway_handover_config_completes_only_after_all_items_move(self):
        items = ["gateway_api_key", "merchant_account", "webhook_endpoint"]
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        for cfg_dir in (("input", "configs"), ("src", "rollback_control", "defaults", "configs")):
            cfg = os.path.join(repo_root, *cfg_dir, "s02_gateway_handover.json")
            res = run_s02_demo(verbose=False, output_dir=self.temp_dir.name, config=cfg)
            self.assertEqual(res["resources"], items)
            self.assertTrue(res["partial_witness_rejected"])
            self.assertTrue(res["premature_completion_blocked"])
            self.assertTrue(res["completion_dispatched_after_verification"])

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

    def test_f3b_repeated_demo_runs_get_their_own_payment(self):
        """A dispute saved by an earlier run stays saved, so the next run must not reuse its payment number."""
        db_file = os.path.join(self.temp_dir.name, "payment_rerun.db")
        cfg = {"db_path": db_file}
        first, second = (
            run_dispute_overlap_demo(verbose=False, output_dir=self.temp_dir.name, config=cfg) for _ in range(2)
        )
        self.assertEqual((first["status"], second["status"]), ("PASSED", "PASSED"))
        self.assertEqual(first["payment_id"], "pay_tx_901")
        self.assertEqual(second["payment_id"], "pay_tx_901_run2")
        playbooks = [
            run_declarative_playbook("S05", verbose=False, output_dir=self.temp_dir.name, db_override=db_file)
            for _ in range(2)
        ]
        outcomes = [[(r["action"], r["outcome"].get("success"), r["outcome"].get("authorized"), r["outcome"].get("dispatched"))
                     for r in run["event_steps"]] for run in playbooks]
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertIn(("dispatch_refund", None, True, True), outcomes[0])
        payments = [run["event_steps"][0]["outcome"]["payment_id"] for run in playbooks]
        self.assertEqual(payments[1], f"{payments[0]}_run2")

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

    def test_s01_both_supplied_configs_preserved_with_provenance_and_completion_comparison(self):
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        defaults_cfg_dir = os.path.join(repo_root, "src", "rollback_control", "defaults", "configs")
        cfg_usd = os.path.join(defaults_cfg_dir, "s01_dispute_overlap.json")
        cfg_eur = os.path.join(defaults_cfg_dir, "s01_with_issuer_posting.json")
        shared_out = os.path.join(self.temp_dir.name, "output")

        # Run both supplied S01 configs against the SAME output directory via CLI
        rc_usd = cli_main(["demo", "--scenario", "S01", "--mode", "mock", "--config", cfg_usd, "--out", shared_out])
        rc_eur = cli_main(["demo", "--scenario", "S01", "--mode", "mock", "--config", cfg_eur, "--out", shared_out])
        self.assertEqual(rc_usd, 0)
        self.assertEqual(rc_eur, 0)

        run_dirs = sorted(
            os.path.join(shared_out, name)
            for name in os.listdir(shared_out)
            if os.path.isdir(os.path.join(shared_out, name))
        )
        self.assertEqual(len(run_dirs), 2, f"Expected 2 preserved run directories, found {run_dirs}")

        traces_by_currency = {}
        saved_configs = {}
        for rdir in run_dirs:
            trace_file = os.path.join(rdir, "dispute_overlap_trace.json")
            cfg_file = os.path.join(rdir, "config.json")
            self.assertTrue(os.path.isfile(trace_file), f"Missing trace in {rdir}")
            self.assertTrue(os.path.isfile(cfg_file), f"Missing config snapshot in {rdir}")
            with open(trace_file, encoding="utf-8") as tf:
                trace = json.load(tf)
            with open(cfg_file, encoding="utf-8") as cf:
                saved_cfg = json.load(cf)

            traces_by_currency[trace["currency"]] = trace
            saved_configs[trace["currency"]] = (cfg_file, saved_cfg)

            # Verify config.json contains ONLY pure resolved scenario inputs (no git/provenance noise)
            self.assertNotIn("_provenance", saved_cfg)
            self.assertFalse(any(k.startswith("git_") for k in saved_cfg))
            self.assertEqual(saved_cfg, trace["config"])

            # Verify provenance in trace JSON (config source, digest, and commit without git subprocess)
            prov = trace["provenance"]
            self.assertEqual(prov["run_id"], trace["run_id"])
            if os.path.exists(os.path.join(repo_root, ".git")):
                self.assertTrue(prov["commit"], "Expected non-empty commit in provenance")
                self.assertEqual(prov["commit_source"], "source_head")
            else:
                self.assertIsNone(prov["commit"], "Expected None commit when running from source ZIP without .git")
                self.assertEqual(prov["commit_source"], "unavailable")
            self.assertNotIn("git_dirty", prov)
            self.assertTrue(prov["config_sha256"])
            self.assertEqual(trace["config"]["currency"], trace["currency"])

        # Both $400 USD and EUR 750 traces must coexist intact
        self.assertEqual(set(traces_by_currency.keys()), {"USD", "EUR"})

        usd_trace = traces_by_currency["USD"]
        self.assertEqual(usd_trace["platform_refund_executed"], 400)
        self.assertEqual(usd_trace["customer_credit_obligation_state"], "OPEN")
        self.assertFalse(usd_trace["completion_notification_delivered"])
        self.assertFalse(usd_trace["post_posting_completion_attempt"]["authorized"])
        self.assertEqual(
            usd_trace["post_posting_completion_attempt"]["error"],
            "BLOCKED_BY_ORIGINAL_OBLIGATION",
        )
        self.assertEqual(
            usd_trace["post_posting_completion_attempt"]["blocking_obligation"],
            "PAYMENT_REFUND_OBLIGATION",
        )
        self.assertEqual(usd_trace["mock_recipient"], "customer@example.com")
        self.assertEqual(usd_trace["mock_recipient_delivery_count"], 1)
        self.assertEqual(usd_trace["mock_recipient_status_notice_count"], 1)
        self.assertEqual(usd_trace["mock_recipient_completion_notice_count"], 0)
        self.assertTrue(usd_trace["provenance"]["config_source"].endswith("s01_dispute_overlap.json"))

        eur_trace = traces_by_currency["EUR"]
        self.assertEqual(eur_trace["platform_refund_executed"], 750)
        self.assertEqual(eur_trace["customer_credit_obligation_state"], "RESOLVED")
        self.assertEqual(eur_trace["dispute_reconciliation_obligation_state"], "ACTIVE")
        self.assertTrue(eur_trace["completion_notification_delivered"])
        self.assertTrue(eur_trace["post_posting_completion_attempt"]["authorized"])
        self.assertTrue(eur_trace["post_posting_completion_attempt"]["delivered"])
        self.assertIsNone(eur_trace["post_posting_completion_attempt"]["error"])
        self.assertIsNone(eur_trace["post_posting_completion_attempt"]["blocking_obligation"])
        self.assertEqual(eur_trace["mock_recipient"], "eu_customer@example.com")
        self.assertEqual(eur_trace["mock_recipient_delivery_count"], 2)
        self.assertEqual(eur_trace["mock_recipient_status_notice_count"], 1)
        self.assertEqual(eur_trace["mock_recipient_completion_notice_count"], 1)
        self.assertTrue(eur_trace["provenance"]["config_source"].endswith("s01_with_issuer_posting.json"))

        # Saved config.json snapshot must be directly replayable via `--config`
        replay_cfg_path = saved_configs["EUR"][0]
        rc_replay = cli_main(["demo", "--scenario", "S01", "--mode", "mock", "--config", replay_cfg_path, "--out", shared_out])
        self.assertEqual(rc_replay, 0)
        run_dirs_after_replay = [
            name for name in os.listdir(shared_out) if os.path.isdir(os.path.join(shared_out, name))
        ]
        self.assertEqual(len(run_dirs_after_replay), 3)

    def test_bundled_bare_config_filename_resolves_from_empty_cwd(self):
        empty_cwd = os.path.join(self.temp_dir.name, "empty_cwd")
        out_dir = os.path.join(self.temp_dir.name, "bare_cfg_runs")
        os.makedirs(empty_cwd, exist_ok=True)
        orig_cwd = os.getcwd()
        try:
            os.chdir(empty_cwd)
            rc = cli_main(
                [
                    "demo",
                    "--scenario",
                    "S01",
                    "--mode",
                    "mock",
                    "--config",
                    "s01_with_issuer_posting.json",
                    "--out",
                    out_dir,
                ]
            )
        finally:
            os.chdir(orig_cwd)

        self.assertEqual(rc, 0)
        run_dirs = [
            os.path.join(out_dir, name)
            for name in os.listdir(out_dir)
            if os.path.isdir(os.path.join(out_dir, name))
        ]
        self.assertEqual(len(run_dirs), 1)
        with open(os.path.join(run_dirs[0], "dispute_overlap_trace.json"), encoding="utf-8") as tf:
            trace = json.load(tf)
        self.assertEqual(trace["currency"], "EUR")
        self.assertEqual(trace["platform_refund_executed"], 750)
        self.assertTrue(trace["provenance"]["config_source"].endswith("s01_with_issuer_posting.json"))

    def test_fig8_independent_host_recovery_and_dispute_block_credit_not_receipt_completion(self):
        """
        Patent R7 Claim 14, [0041], [0121], FIG. 8 (831/840/850/860):
        - Verified FINAL issuer posting resolves PAYMENT_REFUND_OBLIGATION and permits receipt completion
          even while independent HOST_RECOVERY (850) stays OPEN and DISPUTE_MUTUAL_EXCLUSION (831) stays ACTIVE.
        - DISPUTE_MUTUAL_EXCLUSION still strictly blocks additional coordinator-mediated refund/credit actions.
        - If policy explicitly designates HOST_RECOVERY_OBLIGATION as a blocking residual obligation
          (comma-separated blocking_obligation_id), completion remains blocked until both resolve.
        """
        from rollback_control.core.ledger import CoordinatorLedger
        from rollback_control.core.predicates import compute_subject_set_digest
        from rollback_control.simulation.ground_truth import SimulatorGroundTruth
        from rollback_control.storage.sqlite_engine import SQLiteStorageEngine

        with SQLiteStorageEngine(":memory:") as storage:
            coord = CoordinatorLedger(storage_engine=storage)
            sim = SimulatorGroundTruth()
            sim.bind_gateway(coord.gateway)
            tenant, exec_id, pay_id = "tenant_fig8", "exec_fig8_01", "pay_fig8_750"
            _, _, subj_digest = compute_subject_set_digest([pay_id])
            coord.sim_time = 10

            coord.register_obligation(tenant, exec_id, "PAYMENT_REFUND_OBLIGATION", {"type": "CUSTOMER_CREDIT", "state": "OPEN"})
            coord.register_obligation(tenant, exec_id, "HOST_RECOVERY_OBLIGATION", {"type": "HOST_RECOVERY", "state": "OPEN"})
            coord.register_obligation(tenant, exec_id, "DISPUTE_MUTUAL_EXCLUSION", {"type": "DISPUTE_RECONCILIATION", "state": "ACTIVE"})
            coord.exposure_manager.initialize_account(pay_id, 750, "EUR", tenant, "iban_750", sim_time=0)

            posting_ev = coord.verifier_registry.sign_evidence(
                "service_issuer_posting_v1",
                "key_issuer_posting_v1",
                {
                    "evidence_id": f"ev_posting_{pay_id}",
                    "tenant_id": tenant,
                    "payment_id": pay_id,
                    "subject_set_digest": subj_digest,
                    "currency": "EUR",
                    "destination_scope": "iban_750",
                    "amount": 750,
                    "finality": "FINAL",
                    "credit_effect_id": f"bank_credit_{pay_id}",
                    "closure_data": {"bank_settlement_final": True},
                    "observed_time": 10,
                    "valid_until": 600,
                },
            )
            post_res = coord.verify_and_resolve_customer_credit(
                tenant, exec_id, pay_id, "PAYMENT_REFUND_OBLIGATION", posting_ev, expected_amount=750,
                expected_credit_effect_id=f"bank_credit_{pay_id}",
            )
            self.assertTrue(post_res["success"])

            # 1. Additional refund credit MUST remain blocked by DISPUTE_MUTUAL_EXCLUSION (831)
            ref_params = {"payment_id": pay_id, "amount": 100, "currency": "EUR", "idempotency_key": "k_extra_ref"}
            t_ref = coord.issue_authorization_token(
                tenant, exec_id, "occ_extra_ref", "processor_pay_v1", "refund", ref_params, expiry=100
            )
            g1_ref = coord.gateway.authorize(
                tenant, exec_id, t_ref, "occ_extra_ref", "processor_pay_v1", "refund",
                ref_params, "PARTICIPANT_GUARDED", deadline=100
            )
            self.assertFalse(g1_ref["success"])
            self.assertEqual(g1_ref["error"], "BLOCKED_BY_DISPUTE_RECONCILIATION_OBLIGATION")

            # 2. Policy explicitly designating HOST_RECOVERY_OBLIGATION blocks completion while OPEN ([0121])
            comp_params = {"case_id": f"case_{pay_id}", "payment_id": pay_id, "status": "COMPLETED"}
            t_strict = coord.issue_authorization_token(
                tenant, exec_id, "occ_comp_strict", "service_notification_v1",
                "send_completion_notification", comp_params,
                blocking_obligation_id="PAYMENT_REFUND_OBLIGATION,HOST_RECOVERY_OBLIGATION",
                expiry=100, recipient="cust@example.com",
            )
            g1_strict = coord.gateway.authorize(
                tenant, exec_id, t_strict, "occ_comp_strict", "service_notification_v1",
                "send_completion_notification", comp_params, "DISPATCH_GUARDED", deadline=100,
                blocking_obligation_id="PAYMENT_REFUND_OBLIGATION,HOST_RECOVERY_OBLIGATION",
                recipient="cust@example.com",
            )
            self.assertFalse(g1_strict["success"])
            self.assertEqual(g1_strict["error"], "BLOCKED_BY_ORIGINAL_OBLIGATION")
            self.assertEqual(g1_strict["blocking_obligation"], "HOST_RECOVERY_OBLIGATION")

            # 3. Receipt-scoped completion (blocking_obligation_id=PAYMENT_REFUND_OBLIGATION) succeeds
            #    while HOST_RECOVERY remains OPEN (860) and DISPUTE_MUTUAL_EXCLUSION remains ACTIVE (831)
            t_ok = coord.issue_authorization_token(
                tenant, exec_id, "occ_comp_ok", "service_notification_v1",
                "send_completion_notification", comp_params,
                blocking_obligation_id="PAYMENT_REFUND_OBLIGATION",
                expiry=100, recipient="cust@example.com",
            )
            g1_ok = coord.gateway.authorize(
                tenant, exec_id, t_ok, "occ_comp_ok", "service_notification_v1",
                "send_completion_notification", comp_params, "DISPATCH_GUARDED", deadline=100,
                blocking_obligation_id="PAYMENT_REFUND_OBLIGATION",
                recipient="cust@example.com",
            )
            self.assertTrue(g1_ok["success"], f"Expected completion authorization, got {g1_ok}")
            self.assertTrue(coord.gate2_claim(tenant, exec_id, "occ_comp_ok")["success"])
            self.assertTrue(coord.gateway.submit_claimed_outbox_record(tenant, exec_id, "occ_comp_ok", sim)["success"])
            self.assertEqual(len(sim.delivered_notifications), 1)
            self.assertEqual(sim.delivered_notifications[0]["template"], "TPL_COMPLETION_NOTICE_V1")


if __name__ == "__main__":
    unittest.main()
