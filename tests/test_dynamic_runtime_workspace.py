"""
Comprehensive regression tests for dynamic organization workspaces (`runtime.json`),
`rollback-control init` (`--dir`, `--out-dir`, `--repair`, `--force`),
`validate-config`, 4-layer fail-closed validation, custom templates/policies/manifests,
extra workflow successors, declarative playbooks (`S05` + custom org workflows),
frozen `.exe` pointer & auto-bootstrap behavior, and interactive zero-arg menu UX.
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
from typing import Self
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rollback_control import cli as cli_module
from rollback_control.cli import _normalize_user_path_input
from rollback_control.cli import main as cli_main
from rollback_control.runtime_config import _saved_windows_variable_names as _REAL_SAVED_WINDOWS_VARIABLE_NAMES
from rollback_control.runtime_config import get_workspace_state_candidates

# Every variable the password / connection lookup reads; tests clear them so the developer's own settings
# never leak into a result.
_DB_ENV_VARS = (
    "ROLLBACK_CONTROL_DB_PASSWORD_MYSQL",
    "ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL",
    "ROLLBACK_CONTROL_DB_PASSWORD",
    "MYSQL_PWD",
    "PGPASSWORD",
    "ROLLBACK_CONTROL_DB_DSN",
    "ROLLBACK_CONTROL_DB_BACKEND",
)
# Menu [9] asks before saving a database it could not test: 2 = "Save them anyway".
_SAVE_ANYWAY = "2"


class TestDynamicRuntimeWorkspace(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name).resolve()
        self.default_cwd = self.tmp_path / "default_cwd"
        self.default_cwd.mkdir()
        os.chdir(self.default_cwd)
        self.state_file = self.tmp_path / ".active_workspace_state.json"
        # Variables saved in this machine's Windows settings must not change test output (test 34 covers the hint).
        from rollback_control import runtime_config

        saved_vars = mock.patch.object(runtime_config, "_saved_windows_variable_names", return_value=set())
        saved_vars.start()
        self.addCleanup(saved_vars.stop)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self.tmp.cleanup()

    def _run_cli(self, argv: list[str], env_extra: dict[str, str] | None = None) -> tuple[int, str, str]:
        out_buf, err_buf = io.StringIO(), io.StringIO()
        merged_env = dict(os.environ)
        merged_env.pop("ROLLBACK_CONTROL_ASSUME_FROZEN", None)
        merged_env.pop("ROLLBACK_CONTROL_BINARY_DIR", None)
        merged_env["ROLLBACK_CONTROL_STATE_FILE"] = str(self.state_file)
        if env_extra:
            merged_env.update(env_extra)
        with (
            mock.patch.dict(os.environ, merged_env, clear=True),
            contextlib.redirect_stdout(out_buf),
            contextlib.redirect_stderr(err_buf),
        ):
            rc = cli_main(argv)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_1_frozen_exe_first_run_auto_bootstraps_input_and_output_and_reads_edits(self) -> None:
        exe_dir = self.tmp_path / "app_exe_host"
        other_cwd = self.tmp_path / "arbitrary_user_cwd"
        exe_dir.mkdir()
        other_cwd.mkdir()
        os.chdir(other_cwd)

        frozen_env = {
            "ROLLBACK_CONTROL_ASSUME_FROZEN": "1",
            "ROLLBACK_CONTROL_BINARY_DIR": str(exe_dir),
        }

        # 1. First run from an unrelated CWD auto-creates <exe_dir>/runtime.json, input/*, and output/
        rc_doc, out_doc, err_doc = self._run_cli(["doctor"], frozen_env)
        self.assertEqual(rc_doc, 0, err_doc)
        self.assertIn("[WORKSPACE]", out_doc)
        self.assertIn("payment_processor_service", out_doc)
        self.assertIn("work_item_tracking_service", out_doc)
        self.assertTrue((exe_dir / "runtime.json").is_file())
        self.assertTrue((exe_dir / "input" / "configs" / "s01_dispute_overlap.json").is_file())
        self.assertTrue((exe_dir / "input" / "templates" / "approved_templates.json").is_file())
        self.assertTrue((exe_dir / "input" / "policies" / "default_policy.json").is_file())
        self.assertTrue((exe_dir / "input" / "manifests" / "provider_manifests.json").is_file())
        self.assertTrue((exe_dir / "input" / "workflows" / "s01_workflow.json").is_file())
        self.assertTrue((exe_dir / "output").is_dir())

        # 2. External user edits s01_dispute_overlap.json in <exe_dir>/input/configs/
        cfg_file = exe_dir / "input" / "configs" / "s01_dispute_overlap.json"
        cfg_obj = json.loads(cfg_file.read_text(encoding="utf-8"))
        cfg_obj["original_amount"] = 950
        cfg_obj["refund_amount"] = 950
        cfg_obj["max_allowable_credit"] = 950
        cfg_obj["dispute_amount"] = 950
        cfg_obj["currency"] = "GBP"
        cfg_file.write_text(json.dumps(cfg_obj, indent=2), encoding="utf-8")

        # 3. Run demo WITHOUT --config or --out while still sitting in `other_cwd`
        rc_demo, out_demo, err_demo = self._run_cli(["demo", "--scenario", "S01"], frozen_env)
        self.assertEqual(rc_demo, 0, err_demo)
        self.assertIn("[WORKSPACE]", out_demo)
        self.assertIn("GBP 950", out_demo)

        out_runs = [p for p in (exe_dir / "output").iterdir() if p.is_dir()]
        self.assertEqual(len(out_runs), 1)
        trace = json.loads((out_runs[0] / "dispute_overlap_trace.json").read_text(encoding="utf-8"))
        self.assertEqual(trace["currency"], "GBP")
        self.assertEqual(trace["platform_refund_executed"], 950)
        self.assertEqual(trace["retained_overlap_exposure"], 1900)
        self.assertTrue(trace["provenance"].get("runtime_config_digest"))

    def test_2_custom_init_dir_and_out_dir_updates_exe_pointer_and_executes_custom_templates_and_policies(self) -> None:
        exe_dir = self.tmp_path / "app_bin"
        merchant_root = self.tmp_path / "merchant_workspace"
        merchant_in = merchant_root / "input"
        merchant_out = merchant_root / "output"
        exe_dir.mkdir()
        os.chdir(exe_dir)

        frozen_env = {
            "ROLLBACK_CONTROL_ASSUME_FROZEN": "1",
            "ROLLBACK_CONTROL_BINARY_DIR": str(exe_dir),
        }

        # 1. Initialize custom merchant_workspace/input and merchant_workspace/output
        rc_init, out_init, err_init = self._run_cli(
            ["init", "--dir", str(merchant_in), "--out-dir", str(merchant_out)],
            frozen_env,
        )
        self.assertEqual(rc_init, 0, err_init)
        self.assertIn("WORKSPACE INITIALIZED", out_init)
        self.assertTrue((merchant_root / "runtime.json").is_file())
        self.assertTrue((exe_dir / "runtime.json").is_file())

        # 2. Customize notification templates AND S01 policy inside merchant_workspace/input/
        tpl_path = merchant_in / "templates" / "approved_templates.json"
        tpls = json.loads(tpl_path.read_text(encoding="utf-8"))
        tpls["TPL_MERCHANT_PENDING_CUSTOM_V1"] = {
            "version": "2.0",
            "is_completion_template": False,
            "required_fields": ["payment_id", "status", "dispute_id", "assigned_owner"],
            "optional_fields": ["template_id", "ticket_id"],
            "allowed_status": ["MERCHANT_HOLD_INVESTIGATION"],
            "render_format": (
                "MERCHANT_NOTICE[v2.0]: payment={payment_id} dispute={dispute_id} "
                "owner={assigned_owner} status={status} (Under active review)"
            ),
            "description": "Custom organization hold template.",
        }
        tpls["TPL_MERCHANT_FINAL_SETTLED_V1"] = {
            "version": "2.0",
            "is_completion_template": True,
            "required_fields": ["case_id", "status"],
            "optional_fields": ["template_id", "payment_id"],
            "allowed_status": ["SETTLEMENT_VERIFIED"],
            "render_format": "MERCHANT_FINAL[v2.0]: case={case_id} status={status}",
            "description": "Custom organization final completion template.",
        }
        tpl_path.write_text(json.dumps(tpls, indent=2), encoding="utf-8")

        pol_path = merchant_in / "policies" / "default_policy.json"
        pol_obj = json.loads(pol_path.read_text(encoding="utf-8"))
        pol_obj["policy_revision"] = 4
        pol_obj["scenarios"]["S01"]["pending_template_id"] = "TPL_MERCHANT_PENDING_CUSTOM_V1"
        pol_obj["scenarios"]["S01"]["pending_status_code"] = "MERCHANT_HOLD_INVESTIGATION"
        pol_obj["scenarios"]["S01"]["completion_template_id"] = "TPL_MERCHANT_FINAL_SETTLED_V1"
        pol_obj["scenarios"]["S01"]["completion_status_code"] = "SETTLEMENT_VERIFIED"
        pol_path.write_text(json.dumps(pol_obj, indent=2), encoding="utf-8")

        # Enable final issuer posting in merchant_workspace/input/configs/s01_dispute_overlap.json
        s01_cfg_path = merchant_in / "configs" / "s01_dispute_overlap.json"
        s01_cfg = json.loads(s01_cfg_path.read_text(encoding="utf-8"))
        s01_cfg["include_final_issuer_posting"] = True
        s01_cfg_path.write_text(json.dumps(s01_cfg, indent=2), encoding="utf-8")

        # 3. Validate config with ZERO path flags from exe_dir
        rc_val, out_val, err_val = self._run_cli(["validate-config"], frozen_env)
        self.assertEqual(rc_val, 0, err_val)
        self.assertIn("6 approved template(s)", out_val)

        # 4. Run S01 demo with ZERO path flags — must consume merchant_workspace/input and write to merchant_workspace/output!
        rc_run, _out_run, err_run = self._run_cli(["demo", "--scenario", "S01"], frozen_env)
        self.assertEqual(rc_run, 0, err_run)
        out_dirs = [p for p in merchant_out.iterdir() if p.is_dir()]
        self.assertEqual(len(out_dirs), 1)
        trace = json.loads((out_dirs[0] / "dispute_overlap_trace.json").read_text(encoding="utf-8"))
        delivered_tpls = [n["template"] for n in trace["delivered_notifications"]]
        self.assertEqual(
            delivered_tpls,
            ["TPL_MERCHANT_PENDING_CUSTOM_V1", "TPL_MERCHANT_FINAL_SETTLED_V1"],
        )

    def test_3_extra_workflow_successor_and_custom_declarative_playbook_execute_end_to_end(self) -> None:
        ws_in = self.tmp_path / "org_ws" / "input"
        ws_out = self.tmp_path / "org_ws" / "output"
        ws_rt = self.tmp_path / "org_ws" / "runtime.json"

        rc_init, _, err_init = self._run_cli(["init", "--dir", str(ws_in), "--out-dir", str(ws_out)])
        self.assertEqual(rc_init, 0, err_init)

        # 1. Add a 3rd successor (succ_incident_ops_alert) to s01_workflow.json
        wf_s01_path = ws_in / "workflows" / "s01_workflow.json"
        wf_s01 = json.loads(wf_s01_path.read_text(encoding="utf-8"))
        wf_s01["successors"].append(
            {
                "successor_id": "succ_incident_ops_alert",
                "obligation_id": "INCIDENT_OPS_ALERT_OBLIGATION",
                "participant_id": "service_notification_v1",
                "validity_mode": "DISPATCH_GUARDED",
                "accepted_alternatives": ["ALT_INVESTIGATION_TICKET"],
                "required_operation": "notify",
                "required_template_id": "TPL_HOST_ADJUSTMENT_PENDING_V1",
                "required_status_code": "RECOVERY_INVESTIGATION_PENDING",
            }
        )
        wf_s01_path.write_text(json.dumps(wf_s01, indent=2), encoding="utf-8")

        rc_s01, _, err_s01 = self._run_cli(
            ["--runtime", str(ws_rt), "demo", "--scenario", "S01"]
        )
        self.assertEqual(rc_s01, 0, err_s01)
        s01_dirs = [p for p in ws_out.iterdir() if p.is_dir() and p.name.startswith("s01_")]
        self.assertEqual(len(s01_dirs), 1)
        s01_trace = json.loads((s01_dirs[0] / "dispute_overlap_trace.json").read_text(encoding="utf-8"))
        self.assertEqual(len(s01_trace["additional_successor_results"]), 1)
        self.assertEqual(s01_trace["additional_successor_results"][0]["successor_id"], "succ_incident_ops_alert")
        self.assertTrue(s01_trace["additional_successor_results"][0]["dispatched"])
        self.assertEqual(s01_trace["delivered_notifications_count"], 2)

        # 2. Create a brand-new organization playbook `s06_org_chargeback.json` in input/workflows/
        s05_src = json.loads((ws_in / "workflows" / "s05_custom_playbook.json").read_text(encoding="utf-8"))
        s05_src["workflow_id"] = "S06_ORG"
        s05_src["title"] = "Enterprise Custom Chargeback Hold Playbook"
        s05_src["execution_id"] = "exec_org_s06"
        (ws_in / "workflows" / "s06_org_chargeback.json").write_text(
            json.dumps(s05_src, indent=2), encoding="utf-8"
        )

        rc_s06, out_s06, err_s06 = self._run_cli(
            ["--runtime", str(ws_rt), "run", "--workflow", "S06_ORG"]
        )
        self.assertEqual(rc_s06, 0, err_s06)
        self.assertIn("Enterprise Custom Chargeback Hold Playbook", out_s06)
        s06_dirs = [p for p in ws_out.iterdir() if p.is_dir() and p.name.startswith("s06_org_")]
        self.assertEqual(len(s06_dirs), 1)
        s06_trace = json.loads((s06_dirs[0] / "s06_org_playbook_trace.json").read_text(encoding="utf-8"))
        self.assertEqual(s06_trace["final_original_obligation_state"], "RESOLVED")
        self.assertEqual(s06_trace["delivered_notifications_count"], 2)

    def test_4_four_layer_validation_errors_and_non_destructive_init_repair(self) -> None:
        ws_in = self.tmp_path / "val_ws" / "input"
        ws_out = self.tmp_path / "val_ws" / "output"
        ws_rt = self.tmp_path / "val_ws" / "runtime.json"
        self._run_cli(["init", "--dir", str(ws_in), "--out-dir", str(ws_out)])

        # Customize s01 config to prove --repair preserves user edits
        s01_cfg_file = ws_in / "configs" / "s01_dispute_overlap.json"
        s01_cfg = json.loads(s01_cfg_file.read_text(encoding="utf-8"))
        s01_cfg["assigned_owner"] = "preserved_custom_owner"
        s01_cfg_file.write_text(json.dumps(s01_cfg, indent=2), encoding="utf-8")

        # A. Delete default_policy.json -> Layer 1 catches EMPTY_INPUT_DIRECTORY with --repair hint
        pol_file = ws_in / "policies" / "default_policy.json"
        pol_file.unlink()
        rc_miss, _, err_miss = self._run_cli(["--runtime", str(ws_rt), "validate-config"])
        self.assertEqual(rc_miss, 2)
        self.assertIn("EMPTY_INPUT_DIRECTORY", err_miss)
        self.assertIn("--repair", err_miss)

        # Run --repair -> restores default_policy.json while preserving customized s01_dispute_overlap.json!
        rc_rep, _, err_rep = self._run_cli(
            ["init", "--dir", str(ws_in), "--out-dir", str(ws_out), "--repair"]
        )
        self.assertEqual(rc_rep, 0, err_rep)
        self.assertTrue(pol_file.is_file())
        reloaded_s01 = json.loads(s01_cfg_file.read_text(encoding="utf-8"))
        self.assertEqual(reloaded_s01["assigned_owner"], "preserved_custom_owner")
        rc_ok, _, _ = self._run_cli(["--runtime", str(ws_rt), "validate-config"])
        self.assertEqual(rc_ok, 0)

        # B. Layer 2: Invalid JSON syntax reports line & column
        pol_file.write_text('{\n  "policy_revision": 1,\n  "scenarios": {\n', encoding="utf-8")
        rc_syn, _, err_syn = self._run_cli(["--runtime", str(ws_rt), "validate-config"])
        self.assertEqual(rc_syn, 2)
        self.assertIn("INVALID_JSON_SYNTAX", err_syn)
        self.assertIn("line", err_syn)
        self._run_cli(["init", "--dir", str(ws_in), "--out-dir", str(ws_out), "--force"])

        # C. Layer 4: Template completion-smuggling + Workflow cycle + Secret literal caught together
        tpl_file = ws_in / "templates" / "approved_templates.json"
        tpls = json.loads(tpl_file.read_text(encoding="utf-8"))
        tpls["TPL_REFUND_INVESTIGATION_PENDING_V1"]["render_format"] = (
            "Notice: payment={payment_id} dispute={dispute_id} status={status} — refund completed!"
        )
        tpls["TPL_REFUND_INVESTIGATION_PENDING_V1"]["api_key"] = "raw_secret_never_in_json"
        tpl_file.write_text(json.dumps(tpls, indent=2), encoding="utf-8")

        wf_file = ws_in / "workflows" / "s14_workflow.json"
        wf_obj = json.loads(wf_file.read_text(encoding="utf-8"))
        wf_obj["edges"] = [{"from": "node_x", "to": "node_y"}, {"from": "node_y", "to": "node_x"}]
        wf_file.write_text(json.dumps(wf_obj, indent=2), encoding="utf-8")

        rc_multi, _, err_multi = self._run_cli(["--runtime", str(ws_rt), "validate-config"])
        self.assertEqual(rc_multi, 2)
        self.assertIn("TEMPLATE_COMPLETION_SMUGGLING", err_multi)
        self.assertIn("SECURITY_VIOLATION_SECRET_IN_CONFIG", err_multi)
        self.assertIn("WORKFLOW_DAG_CYCLE_DETECTED", err_multi)

    def test_5_interactive_console_menu_on_zero_arg_frozen_launch(self) -> None:
        exe_dir = self.tmp_path / "menu_exe"
        exe_dir.mkdir()
        os.chdir(exe_dir)

        frozen_env = {
            "ROLLBACK_CONTROL_ASSUME_FROZEN": "1",
            "ROLLBACK_CONTROL_BINARY_DIR": str(exe_dir),
        }
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True

        # [1] is init, [2] is doctor+validate-config, [3] is Scenario S01
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=["2", "3", "Q"]),
        ):
            rc, out, err = self._run_cli([], frozen_env)

        self.assertEqual(rc, 0, err)
        self.assertIn("ROLLBACK_CONTROL INTERACTIVE CONSOLE", out)
        self.assertIn("[1] Initialize Custom External Workspace Directory (init)", out)
        self.assertIn("[BOOTSTRAP]", out)
        self.assertIn("CONFIGURATION STATUS: VALID", out)
        self.assertIn("S01 / DISPUTE OVERLAP DEMONSTRATION SUMMARY", out)

    def test_6_dev_mode_zero_arg_interactive_menu_option_1_init_and_cross_session_persistence(self) -> None:
        dev_cwd = self.tmp_path / "clean_dev_cwd"
        other_cwd = self.tmp_path / "later_session_cwd"
        target_ws = self.tmp_path / "custom_from_menu"
        dev_cwd.mkdir()
        other_cwd.mkdir()
        os.chdir(dev_cwd)

        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True

        # Select [1] -> cancel (""), then [1] -> target_ws, then [2] validate+doctor, then [Q]
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=["1", "", "1", str(target_ws), "2", "Q"]),
        ):
            rc, out, err = self._run_cli([])

        self.assertEqual(rc, 0, err)
        self.assertIn("ROLLBACK_CONTROL INTERACTIVE CONSOLE", out)
        self.assertIn("[1] Initialize Custom External Workspace Directory (init)", out)
        self.assertFalse((dev_cwd / "runtime.json").exists())
        self.assertTrue((target_ws / "runtime.json").is_file())
        self.assertTrue((target_ws / "input" / "configs" / "s01_dispute_overlap.json").is_file())
        self.assertTrue((target_ws / "output").is_dir())

        # Customize s01_dispute_overlap.json inside target_ws/input/configs/
        s01_cfg_path = target_ws / "input" / "configs" / "s01_dispute_overlap.json"
        s01_cfg = json.loads(s01_cfg_path.read_text(encoding="utf-8"))
        s01_cfg["original_amount"] = 640
        s01_cfg["refund_amount"] = 640
        s01_cfg["max_allowable_credit"] = 640
        s01_cfg["dispute_amount"] = 640
        s01_cfg["currency"] = "AUD"
        s01_cfg_path.write_text(json.dumps(s01_cfg, indent=2), encoding="utf-8")

        # Next session from a completely different CWD remembers target_ws and preserves edits!
        os.chdir(other_cwd)
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=["3", "Q"]),
        ):
            rc2, out2, err2 = self._run_cli([])

        self.assertEqual(rc2, 0, err2)
        self.assertIn("AUD 640", out2)
        out_runs = [p for p in (target_ws / "output").iterdir() if p.is_dir()]
        self.assertEqual(len(out_runs), 1)

    def test_7_skip_init_direct_option_3_creates_tracks_and_preserves_edits(self) -> None:
        first_cwd = self.tmp_path / "direct_run_ws"
        second_cwd = self.tmp_path / "different_dir"
        first_cwd.mkdir()
        second_cwd.mkdir()
        os.chdir(first_cwd)

        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True

        # User skips [1] (init) and directly executes [3] (Scenario S01)
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=["3", "Q"]),
        ):
            rc1, out1, err1 = self._run_cli([])

        self.assertEqual(rc1, 0, err1)
        self.assertIn("[BOOTSTRAP]", out1)
        cfg_path = first_cwd / "input" / "configs" / "s01_dispute_overlap.json"
        self.assertTrue(cfg_path.is_file())
        self.assertTrue((first_cwd / "runtime.json").is_file())
        self.assertEqual(len([p for p in (first_cwd / "output").iterdir() if p.is_dir()]), 1)

        # User manually customizes values in input/configs/s01_dispute_overlap.json
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        cfg["original_amount"] = 880
        cfg["refund_amount"] = 880
        cfg["max_allowable_credit"] = 880
        cfg["dispute_amount"] = 880
        cfg["currency"] = "CAD"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # Next launch (even from second_cwd) reuses first_cwd/input without overwriting CAD 880
        os.chdir(second_cwd)
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=["3", "Q"]),
        ):
            rc2, out2, err2 = self._run_cli([])

        self.assertEqual(rc2, 0, err2)
        self.assertIn("CAD 880", out2)
        reloaded_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(reloaded_cfg["currency"], "CAD")
        self.assertEqual(reloaded_cfg["original_amount"], 880)
        self.assertEqual(len([p for p in (first_cwd / "output").iterdir() if p.is_dir()]), 2)

    def test_8_reinit_existing_workspace_warns_lowercase_yn_case_insensitive_preserve_vs_reset(self) -> None:
        ws_root = self.tmp_path / "guarded_ws"
        ws_in = ws_root / "input"
        ws_out = ws_root / "output"

        # 1. Initial creation (no existing artifacts -> no warning prompt)
        rc_init, out_init, err_init = self._run_cli(
            ["init", "--dir", str(ws_in), "--out-dir", str(ws_out)]
        )
        self.assertEqual(rc_init, 0, err_init)
        self.assertNotIn("(y/n)", out_init)

        # Customize S01 config, add an extra custom config file, and generate an output run
        s01_cfg_path = ws_in / "configs" / "s01_dispute_overlap.json"
        s01_cfg = json.loads(s01_cfg_path.read_text(encoding="utf-8"))
        s01_cfg["original_amount"] = 999
        s01_cfg["refund_amount"] = 999
        s01_cfg["max_allowable_credit"] = 999
        s01_cfg["dispute_amount"] = 999
        s01_cfg["currency"] = "CHF"
        s01_cfg_path.write_text(json.dumps(s01_cfg, indent=2), encoding="utf-8")
        extra_file = ws_in / "configs" / "custom_extra.json"
        extra_file.write_text(json.dumps(s01_cfg, indent=2), encoding="utf-8")

        rc_demo, _, err_demo = self._run_cli(["demo", "--scenario", "S01"])
        self.assertEqual(rc_demo, 0, err_demo)
        self.assertEqual(len([p for p in ws_out.iterdir() if p.is_dir()]), 1)

        # 2. Re-run CLI `init` and answer uppercase "N" -> preserves edits & output, shows `(y/n)` (not `y/N`)
        prompts_seen: list[str] = []

        def fake_input_upper_n(prompt: str = "") -> str:
            prompts_seen.append(prompt)
            return "N"

        with mock.patch("builtins.input", side_effect=fake_input_upper_n):
            rc_no, out_no, err_no = self._run_cli(
                ["init", "--dir", str(ws_in), "--out-dir", str(ws_out)]
            )
        self.assertEqual(rc_no, 0, err_no)
        self.assertIn("[WARNING]", out_no)
        self.assertTrue(any("(y/n)" in p for p in prompts_seen), f"Expected '(y/n)' in {prompts_seen}")
        self.assertFalse(any("y/N" in p or "Y/N" in p for p in prompts_seen))
        self.assertEqual(json.loads(s01_cfg_path.read_text(encoding="utf-8"))["currency"], "CHF")
        self.assertTrue(extra_file.is_file())
        self.assertEqual(len([p for p in ws_out.iterdir() if p.is_dir()]), 1)

        # 3. Interactive menu [1]: test lowercase "n" (continues with CHF 999), then [1] with uppercase "Y" (resets to USD 400)
        os.chdir(ws_root)
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch(
                "builtins.input",
                side_effect=[
                    "1", "", "n",   # [1] init -> Enter (current ws) -> 'n' (keep existing CHF 999)
                    "3",            # [3] Run S01 -> must still run with CHF 999!
                    "1", "", "Y",   # [1] init -> Enter (current ws) -> 'Y' (delete & recreate defaults!)
                    "3",            # [3] Run S01 -> must now run with default USD 400!
                    "Q",
                ],
            ),
        ):
            rc_menu, out_menu, err_menu = self._run_cli([])

        self.assertEqual(rc_menu, 0, err_menu)
        self.assertIn("CHF 999", out_menu)
        self.assertIn("USD 400", out_menu)
        # Extra custom file & old CHF output runs were wiped during the 'Y' clean reset; only the new USD run remains
        self.assertFalse(extra_file.exists())
        self.assertEqual(json.loads(s01_cfg_path.read_text(encoding="utf-8"))["currency"], "USD")
        self.assertEqual(json.loads(s01_cfg_path.read_text(encoding="utf-8"))["original_amount"], 400)
        remaining_runs = [p for p in ws_out.iterdir() if p.is_dir()]
        self.assertEqual(len(remaining_runs), 1)
        reset_trace = json.loads((remaining_runs[0] / "dispute_overlap_trace.json").read_text(encoding="utf-8"))
        self.assertEqual(reset_trace["currency"], "USD")

    def test_9_macos_app_bundle_finder_cwd_and_apptranslocation_parity(self) -> None:
        # 1. Verify Darwin Application Support candidate path resolution
        fake_home = self.tmp_path / "Users" / "macuser"
        fake_home.mkdir(parents=True)
        clean_mods = {k: v for k, v in sys.modules.items() if k not in ("unittest", "pytest")}
        env_no_override = {k: v for k, v in os.environ.items() if k not in ("ROLLBACK_CONTROL_STATE_FILE", "XDG_CONFIG_HOME")}
        with (
            mock.patch.dict(os.environ, env_no_override, clear=True),
            mock.patch.dict(sys.modules, clean_mods, clear=True),
            mock.patch("sys.platform", "darwin"),
            mock.patch("pathlib.Path.home", return_value=fake_home),
        ):
            darwin_candidates = get_workspace_state_candidates()
        self.assertTrue(
            any("Library" in c.parts and "Application Support" in c.parts for c in darwin_candidates),
            f"Expected macOS Library/Application Support in {darwin_candidates}",
        )

        # 2. macOS .app bundle double-clicked in Finder (CWD = $HOME, binary inside .app/Contents/MacOS)
        downloads_dir = fake_home / "Downloads" / "RollbackApp"
        macos_bin_dir = downloads_dir / "rollback-control.app" / "Contents" / "MacOS"
        macos_bin_dir.mkdir(parents=True)
        os.chdir(fake_home)  # Finder sets CWD to $HOME

        macos_app_env = {
            "ROLLBACK_CONTROL_ASSUME_FROZEN": "1",
            "ROLLBACK_CONTROL_BINARY_DIR": str(macos_bin_dir),
        }
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=["3", "Q"]),
        ):
            rc_app, out_app, err_app = self._run_cli([], macos_app_env)

        self.assertEqual(rc_app, 0, err_app)
        self.assertIn("S01 / DISPUTE OVERLAP DEMONSTRATION SUMMARY", out_app)
        # Workspace is created beside rollback-control.app (NOT inside .app/Contents/MacOS!)
        self.assertTrue((downloads_dir / "runtime.json").is_file())
        self.assertTrue((downloads_dir / "input" / "configs" / "s01_dispute_overlap.json").is_file())
        self.assertFalse((macos_bin_dir / "runtime.json").exists())
        self.assertFalse((macos_bin_dir / "input").exists())

        # 3. macOS Gatekeeper AppTranslocation (read-only ephemeral mount) falls back to ~/rollback_control_workspace
        translocated_dir = (
            self.tmp_path / "private" / "var" / "folders" / "xx" / "AppTranslocation" / "UUID-123" / "d"
        )
        translocated_dir.mkdir(parents=True)
        trans_state = self.tmp_path / "mac_app_support_state.json"
        trans_env = {
            "ROLLBACK_CONTROL_ASSUME_FROZEN": "1",
            "ROLLBACK_CONTROL_BINARY_DIR": str(translocated_dir),
            "ROLLBACK_CONTROL_STATE_FILE": str(trans_state),
        }
        with (
            mock.patch("pathlib.Path.home", return_value=fake_home),
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=["2", "Q"]),
        ):
            rc_tr, _out_tr, err_tr = self._run_cli([], trans_env)

        self.assertEqual(rc_tr, 0, err_tr)
        fallback_ws = fake_home / "rollback_control_workspace"
        self.assertTrue((fallback_ws / "runtime.json").is_file())
        self.assertTrue((fallback_ws / "input" / "configs" / "s01_dispute_overlap.json").is_file())
        self.assertTrue(trans_state.is_file())
        self.assertFalse((translocated_dir / "runtime.json").exists())

    def test_10_macos_ds_store_appledouble_and_finder_drag_drop_paths(self) -> None:
        # 1. Verify Finder drag-and-drop path normalization (quotes & POSIX backslash-escaped spaces)
        self.assertEqual(
            _normalize_user_path_input("'/Users/alice/My Rollback Workspace' ", is_posix=True),
            "/Users/alice/My Rollback Workspace",
        )
        self.assertEqual(
            _normalize_user_path_input('"/Users/alice/My Rollback Workspace"', is_posix=True),
            "/Users/alice/My Rollback Workspace",
        )
        self.assertEqual(
            _normalize_user_path_input(r"/Users/alice/My\ Rollback\ Workspace ", is_posix=True),
            "/Users/alice/My Rollback Workspace",
        )

        # 2. Pre-populated `.DS_Store` & `._*` in a new Finder folder does NOT trigger a false (y/n) warning
        mac_ws = self.tmp_path / "Mac Finder Workspace"
        (mac_ws / "input").mkdir(parents=True)
        (mac_ws / "input" / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
        (mac_ws / "input" / "._DS_Store").write_bytes(b"\x00\x05\x16\x07Mac OS X")

        dev_cwd = self.tmp_path / "mac_terminal_cwd"
        dev_cwd.mkdir()
        os.chdir(dev_cwd)

        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        # Simulate dragging folder with spaces into Terminal wrapped in single quotes at Option [1]
        quoted_drag_path = f"'{mac_ws}'"
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=["1", quoted_drag_path, "Q"]),
        ):
            rc_init, out_init, err_init = self._run_cli([])

        self.assertEqual(rc_init, 0, err_init)
        self.assertNotIn("[WARNING]", out_init)
        self.assertTrue((mac_ws / "runtime.json").is_file())

        # 3. Drop binary `.DS_Store` and AppleDouble `._s01_dispute_overlap.json` inside all 5 input subfolders
        for sub in ("configs", "policies", "templates", "manifests", "workflows"):
            (mac_ws / "input" / sub / ".DS_Store").write_bytes(b"\x00\x00\x00\x01Bud1")
            (mac_ws / "input" / sub / f"._macos_resource_{sub}.json").write_bytes(
                b"\x00\x05\x16\x07\x00\x02\x00\x00Mac OS X        \xff\xfe\x00\x00"
            )

        # Must validate and execute Scenario S01 cleanly without choking on AppleDouble `._*.json` binary files
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=["2", "3", "Q"]),
        ):
            rc_run, out_run, err_run = self._run_cli([])

        self.assertEqual(rc_run, 0, err_run)
        self.assertIn("CONFIGURATION STATUS: VALID", out_run)
        self.assertIn("S01 / DISPUTE OVERLAP DEMONSTRATION SUMMARY", out_run)

    def test_11_init_from_cwd_with_local_runtime_warns_about_precedence_without_breaking_local_discovery(self) -> None:
        ws_a = self.tmp_path / "ws_alpha"
        ws_b = self.tmp_path / "ws_beta"
        neutral_cwd = self.tmp_path / "neutral_cwd"
        neutral_cwd.mkdir()

        # 1. Initialize Workspace A and move into ws_a (so CWD contains a local runtime.json)
        rc_a, out_a, err_a = self._run_cli(["init", "--dir", str(ws_a / "input"), "--out-dir", str(ws_a / "output")])
        self.assertEqual(rc_a, 0, err_a)
        self.assertNotIn("[NOTE]", out_a)
        os.chdir(ws_a)

        # 2. Initialize Workspace B from inside ws_a -> prints [NOTE] warning that ws_a/runtime.json shadows pointer
        rc_b, out_b, err_b = self._run_cli(["init", "--dir", str(ws_b / "input"), "--out-dir", str(ws_b / "output")])
        self.assertEqual(rc_b, 0, err_b)
        self.assertIn("[NOTE]", out_b)
        self.assertIn(str((ws_a / "runtime.json").resolve()), out_b)
        self.assertIn(f'--runtime "{(ws_b / "runtime.json").resolve()}"', out_b)

        # 3. CWD ./runtime.json precedence remains intact when running bare demo from ws_a
        rc_local, _, err_local = self._run_cli(["demo", "--scenario", "S01"])
        self.assertEqual(rc_local, 0, err_local)
        self.assertEqual(len([p for p in (ws_a / "output").iterdir() if p.is_dir()]), 1)
        self.assertEqual(len([p for p in (ws_b / "output").iterdir() if p.is_dir()]), 0)

        # 4. Passing explicit --runtime targets ws_b from inside ws_a
        rc_explicit, _, err_explicit = self._run_cli(
            ["--runtime", str(ws_b / "runtime.json"), "demo", "--scenario", "S01"]
        )
        self.assertEqual(rc_explicit, 0, err_explicit)
        self.assertEqual(len([p for p in (ws_b / "output").iterdir() if p.is_dir()]), 1)

        # 5. From a neutral CWD without ./runtime.json, the saved active pointer targets ws_b
        os.chdir(neutral_cwd)
        rc_ptr, _, err_ptr = self._run_cli(["demo", "--scenario", "S01"])
        self.assertEqual(rc_ptr, 0, err_ptr)
        self.assertEqual(len([p for p in (ws_b / "output").iterdir() if p.is_dir()]), 2)

        # 6. Frozen binary pointer at <exe_dir>/runtime.json forwards to ws_c -> no false-positive [NOTE]
        exe_dir = self.tmp_path / "frozen_bin"
        ws_c = self.tmp_path / "ws_gamma"
        exe_dir.mkdir()
        os.chdir(exe_dir)
        frozen_env = {
            "ROLLBACK_CONTROL_ASSUME_FROZEN": "1",
            "ROLLBACK_CONTROL_BINARY_DIR": str(exe_dir),
        }
        rc_c, out_c, err_c = self._run_cli(
            ["init", "--dir", str(ws_c / "input"), "--out-dir", str(ws_c / "output")],
            frozen_env,
        )
        self.assertEqual(rc_c, 0, err_c)
        self.assertNotIn("[NOTE]", out_c)

    def test_12_menu_zero_redisplays_menu_and_invalid_input_is_friendly_and_non_fatal(self) -> None:
        exe_dir = self.tmp_path / "menu_nav_exe"
        exe_dir.mkdir()
        os.chdir(exe_dir)
        frozen_env = {"ROLLBACK_CONTROL_ASSUME_FROZEN": "1", "ROLLBACK_CONTROL_BINARY_DIR": str(exe_dir)}
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True

        pasted_line = "(.venv) PS D:\\EBA1A\\workspace\\rollback-control> rollback-control.exe"
        prompts: list[str] = []
        answers = iter(["", "abc", pasted_line, "\x1b[A", "10", "3", "0", "m", "?", "9", "zz", "C", "Q"])

        def fake_input(prompt: str = "") -> str:
            prompts.append(prompt)
            return next(answers)

        with mock.patch("sys.stdin", fake_stdin), mock.patch("builtins.input", side_effect=fake_input):
            rc, out, err = self._run_cli([], frozen_env)

        self.assertEqual(rc, 0, err)
        # Every main-menu prompt advertises 0 (menu) and Q (quit).
        main_prompts = [p for p in prompts if p.startswith("Select an action")]
        self.assertTrue(main_prompts)
        self.assertTrue(all(p == cli_module.MAIN_MENU_PROMPT for p in main_prompts))
        self.assertIn("0 = Main Menu", cli_module.MAIN_MENU_PROMPT)
        # Blank Enter re-prompts instead of quitting: the run continued through all scripted answers.
        self.assertIn("S01 / DISPUTE OVERLAP DEMONSTRATION SUMMARY", out)
        # Invalid entries: friendly message, echoed as typed (never uppercased), bounded, control chars masked.
        self.assertIn("[INVALID SELECTION] 'abc' is not a menu option.", out)
        self.assertIn("[INVALID SELECTION] '10' is not a menu option.", out)
        self.assertNotIn("'ABC'", out)
        self.assertNotIn("Unrecognized selection", out)
        self.assertIn("[INVALID SELECTION] '?[A' is not a menu option.", out)
        self.assertIn(f"'{pasted_line[:37]}...'", out)
        self.assertNotIn(pasted_line, out)
        # Action completion hint, then 0 / m / ? each redisplay the full menu (1 initial + 3 on demand).
        self.assertIn(cli_module.MENU_ACTION_FINISHED_HINT, out)
        self.assertEqual(out.count("[9] Configure Database Backend"), 4)
        self.assertEqual(out.count("[0] Show This Main Menu"), 4)
        # Storage wizard rejects bad input with a clear message and leaves runtime.json untouched.
        self.assertIn("[INVALID SELECTION] 'zz' is not a backend option. Enter 1-4", out)
        self.assertIn("Database configuration cancelled. Storage settings unchanged.", out)
        self.assertIn("Exiting rollback_control.", out)

    def test_13_echo_and_type_ahead_flush_are_safe_for_redirected_stdin(self) -> None:
        self.assertEqual(cli_module._echo_user_input("  3x  "), "3x")
        self.assertEqual(cli_module._echo_user_input("a\tb"), "a?b")
        self.assertEqual(len(cli_module._echo_user_input("x" * 500)), cli_module._MAX_ECHOED_SELECTION_CHARS)
        # Substituted (non-process) stdin must never be drained, even when it claims to be a TTY.
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        with mock.patch("sys.stdin", fake_stdin):
            self.assertFalse(cli_module._discard_pending_console_input())
        fake_stdin.read.assert_not_called()
        fake_stdin.fileno.assert_not_called()


    # ------------------------------------------------------------------ storage wizard (menu [9])
    def _run_storage_wizard(self, answers: list[str], *, ws_name: str) -> tuple[int, str, str, Path, bytes]:
        """Launch the frozen console in a fresh folder, run [9] with `answers`, then quit."""
        exe_dir = self.tmp_path / ws_name
        exe_dir.mkdir()
        os.chdir(exe_dir)
        frozen_env = {"ROLLBACK_CONTROL_ASSUME_FROZEN": "1", "ROLLBACK_CONTROL_BINARY_DIR": str(exe_dir)}
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        # First session just bootstraps the workspace so we can snapshot runtime.json before [9].
        with mock.patch("sys.stdin", fake_stdin), mock.patch("builtins.input", side_effect=["Q"]):
            self._run_cli([], frozen_env)
        rt_file = exe_dir / "runtime.json"
        before = rt_file.read_bytes()
        it = iter(["9", *answers, "Q"])

        def fake_input(prompt: str = "") -> str:
            value = next(it)
            if value == "<EOF>":
                raise EOFError
            if value == "<CTRL-C>":
                raise KeyboardInterrupt
            return value

        with mock.patch("sys.stdin", fake_stdin), mock.patch("builtins.input", side_effect=fake_input):
            rc, out, err = self._run_cli([], frozen_env)
        return rc, out, err, rt_file, before

    @staticmethod
    def _storage_of(rt_file: Path) -> dict[str, object]:
        return dict(json.loads(rt_file.read_text(encoding="utf-8-sig"))["storage"])

    def test_driver_install_hint_can_be_pasted_into_the_platform_shells(self) -> None:
        command = '"/env dir/python" -m pip install "psycopg[binary,pool]>=3.2.0"'
        expected = {
            "win32": [f"Install them with (PowerShell): & {command}", f"Install them with (Command Prompt): {command}"],
            "linux": [f"Install them with: {command}"],
            "darwin": [f"Install them with: {command}"],
        }
        for platform, lines in expected.items():
            out = io.StringIO()
            with (
                self.subTest(platform=platform),
                mock.patch.object(cli_module, "is_frozen_executable", return_value=False),
                mock.patch.object(cli_module.sys, "platform", platform),
                mock.patch.object(cli_module.sys, "executable", "/env dir/python"),
                contextlib.redirect_stdout(out),
            ):
                cli_module._print_driver_missing("postgresql", "psycopg")
            hints = [line for line in out.getvalue().splitlines() if line.startswith("Install them with")]
            self.assertEqual(hints, lines)

    def test_14_storage_wizard_reprompts_each_invalid_answer_and_saves_only_valid_values(self) -> None:
        with mock.patch.object(cli_module, "missing_storage_drivers", return_value=["psycopg"]):
            rc, out, err, rt_file, _ = self._run_storage_wizard(
                [
                    "7", "3",                       # invalid backend choice is re-asked, then PostgreSQL
                    "db host", "db.internal",       # host with a space rejected
                    "99999", "0", "abc", "+5", "6543",  # out-of-range / non-numeric / signed ports rejected
                    "", "",                         # database + username defaults
                    "requir", "VERIFY-FULL",        # SSL typo rejected; case-insensitive valid mode accepted
                    "bth", "both",                  # trace storage typo rejected
                    "maybe", "y",                   # confirmation must be Y/N
                    _SAVE_ANYWAY,                   # the driver is missing, so it could not be tested
                ],
                ws_name="wizard_valid",
            )
        self.assertEqual(rc, 0, err)
        self.assertIn("[DRIVER MISSING] The PostgreSQL driver package(s) are not installed: psycopg.", out)
        self.assertIn("[INVALID SELECTION] '7' is not a backend option.", out)
        self.assertIn("[INVALID INPUT] 'db host' — the host name must not contain spaces", out)
        for bad in ("99999", "0", "abc", "+5"):
            self.assertIn(f"[INVALID INPUT] '{bad}' — the port must be a whole number from 1 to 65535.", out)
        self.assertIn("[INVALID INPUT] 'requir' — SSL/TLS mode must be one of:", out)
        self.assertIn("[INVALID INPUT] 'bth' — trace storage must be auto (database only) or both (database + disk).", out)
        self.assertIn("[INVALID INPUT] Please answer y (save) or n (discard).", out)
        self.assertIn("[NOTE] For verify-ca / verify-full", out)
        self.assertIn("Exiting rollback_control.", out)
        storage = self._storage_of(rt_file)
        self.assertEqual(
            (storage["backend"], storage["host"], storage["port"], storage["ssl_mode"], storage["trace_sink"]),
            ("postgresql", "db.internal", 6543, "verify-full", "both"),
        )
        self.assertEqual((storage["database"], storage["username"]), ("rollback_control", "rollback_user"))
        self.assertNotIn("password", storage)

    def test_15_storage_wizard_cancel_decline_eof_and_ctrl_c_leave_runtime_json_byte_identical(self) -> None:
        cases = {
            "cancel": ["C"],
            "decline": ["4", "", "", "", "", "", "", "n"],
            "eof_mid_wizard": ["3", "localhost", "<EOF>"],
            "ctrl_c_mid_wizard": ["4", "<CTRL-C>"],
            "ctrl_c_at_confirm": ["1", "<CTRL-C>"],
        }
        for name, answers in cases.items():
            with self.subTest(name):
                rc, out, err, rt_file, before = self._run_storage_wizard(answers, ws_name=f"wizard_{name}")
                self.assertEqual(rc, 0, err)
                self.assertNotIn("Traceback", err)
                self.assertEqual(rt_file.read_bytes(), before, f"{name} modified runtime.json")
                self.assertRegex(out, r"Database configuration (cancelled|discarded)\. Storage settings unchanged\.")
                self.assertIn("Exiting rollback_control.", out)

    def test_16_storage_wizard_sqlite_path_rejects_folders_and_accepts_quoted_drag_drop_file(self) -> None:
        rc, out, err, rt_file, _ = self._run_storage_wizard(
            ["2", ":memory:", "output", "./output/", '"./data/run state.db"', "y"],
            ws_name="wizard_sqlite",
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("use option [1] for an in-memory database", out)
        self.assertEqual(out.count("the path points to a folder"), 2)
        storage = self._storage_of(rt_file)
        self.assertEqual((storage["backend"], storage["sqlite_file"]), ("sqlite", "./data/run state.db"))

    def test_17_apply_storage_settings_restores_exact_bytes_when_validation_fails(self) -> None:
        from rollback_control.runtime_config import WorkspaceConfigError, apply_runtime_storage_settings

        exe_dir = self.tmp_path / "apply_restore"
        exe_dir.mkdir()
        os.chdir(exe_dir)
        rc, _, err = self._run_cli(["init", "--dir", str(exe_dir / "input"), "--out-dir", str(exe_dir / "output")])
        self.assertEqual(rc, 0, err)
        rt_file = exe_dir / "runtime.json"
        # BOM + CRLF prove the restore is byte-exact rather than a JSON re-serialization.
        original = b"\xef\xbb\xbf" + rt_file.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
        rt_file.write_bytes(original)

        invalid_settings: list[dict[str, object]] = [
            {"backend": "postgresql", "port": 99999},
            {"backend": "postgresql", "ssl_mode": "bogus"},
            {"backend": "memory", "trace_sink": "db"},
        ]
        for settings in invalid_settings:
            with self.subTest(settings), self.assertRaises(WorkspaceConfigError):
                apply_runtime_storage_settings(rt_file, **settings)
            self.assertEqual(rt_file.read_bytes(), original)

        with (
            mock.patch("rollback_control.runtime_config.load_runtime_bundle", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            apply_runtime_storage_settings(rt_file, backend="sqlite", sqlite_file="./x.db")
        self.assertEqual(rt_file.read_bytes(), original)
        self.assertEqual([p.name for p in exe_dir.glob(".runtime.json.*.tmp")], [])

        bundle = apply_runtime_storage_settings(rt_file, backend="sqlite", sqlite_file="./ok.db", trace_sink="auto")
        self.assertEqual(bundle.runtime_config.storage.backend, "sqlite")
        self.assertEqual(self._storage_of(rt_file)["sqlite_file"], "./ok.db")

    # ------------------------------------------------------------------ menu [9] password + database bootstrap
    _MYSQL_ANSWERS = ("4", "", "", "rollback_control_db", "amitd", "", "", "y")  # MySQL on localhost:3306, saved
    _PG_ANSWERS = ("3", "", "", "rollback_control_db", "amitd", "", "", "y")  # PostgreSQL on localhost:5432, saved

    def _run_db_wizard(
        self,
        answers: list[str],
        *,
        ws_name: str,
        probe_results: list[object],
        create: object = True,
        missing: list[str] | None = None,
        env: dict[str, str] | None = None,
    ) -> tuple[str, Path, mock.Mock, mock.Mock]:
        from rollback_control import runtime_config

        create_mock = mock.Mock(side_effect=create) if isinstance(create, BaseException) else mock.Mock(return_value=create)
        probe_mock = mock.Mock(side_effect=probe_results)
        with (
            mock.patch.object(cli_module, "missing_storage_drivers", return_value=missing or []),
            mock.patch.object(cli_module, "probe_database", probe_mock),
            mock.patch.object(cli_module, "create_database_if_missing", create_mock),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            for var in _DB_ENV_VARS:
                os.environ.pop(var, None)
            os.environ.update(env or {})
            if missing:
                answers = [*answers, _SAVE_ANYWAY]
            rc, out, err, rt_file, _ = self._run_storage_wizard(answers, ws_name=ws_name)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(runtime_config._SESSION_DB_PASSWORDS, {}, "session passwords must be cleared on quit")
        return out, rt_file, probe_mock, create_mock

    def test_18_wizard_asks_password_creates_missing_database_and_never_stores_password(self) -> None:
        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        out, rt_file, probe, create = self._run_db_wizard(
            [*self._MYSQL_ANSWERS, "Pa$$-w0rd!", "y"],  # password, then y = create the database
            ws_name="wizard_db_create",
            probe_results=[
                ProbeResult(ProbeStatus.DATABASE_MISSING, "(1049, \"Unknown database 'rollback_control_db'\")"),
                ProbeResult(ProbeStatus.OK, "", 18),
            ],
        )
        self.assertIn("Testing the MySQL connection to amitd@localhost:3306/rollback_control_db", out)
        self.assertIn("[DATABASE NOT FOUND] Database 'rollback_control_db' does not exist on localhost:3306.", out)
        self.assertIn("[CREATED] Database 'rollback_control_db' created on localhost:3306.", out)
        self.assertIn("[CONNECTED] MySQL database 'rollback_control_db' on localhost:3306 is ready (18 tables).", out)
        self.assertIn("kept in memory for this session only", out)
        create.assert_called_once()
        self.assertEqual(create.call_args.args[0].password, "Pa$$-w0rd!")
        self.assertEqual([c.args[0].password for c in probe.call_args_list], ["Pa$$-w0rd!", "Pa$$-w0rd!"])
        self.assertNotIn("Pa$$-w0rd!", out)
        self.assertNotIn("Pa$$-w0rd!", rt_file.read_text(encoding="utf-8-sig"))
        self.assertNotIn("password", self._storage_of(rt_file))
        self.assertEqual(list(rt_file.parent.glob(".env*")), [])

    def test_19_wizard_reuses_existing_database_and_retries_wrong_password(self) -> None:
        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        auth = ProbeResult(ProbeStatus.AUTH_FAILED, "(1045, \"Access denied for user 'amitd'@'localhost'\")")
        out, _, probe, create = self._run_db_wizard(
            [*self._MYSQL_ANSWERS, "bad1", "bad2", "good"],
            ws_name="wizard_db_retry",
            probe_results=[auth, auth, ProbeResult(ProbeStatus.OK, "", 18)],
        )
        self.assertEqual(
            out.count("[LOGIN FAILED] MySQL rejected user 'amitd' with the password entered: wrong username or password."),
            2,
        )
        self.assertIn("2 attempt(s) left", out)
        self.assertIn("1 attempt(s) left", out)
        self.assertIn("[CONNECTED]", out)
        self.assertEqual([c.args[0].password for c in probe.call_args_list], ["bad1", "bad2", "good"])
        create.assert_not_called()  # existing database: never created, dropped or altered

        out, _, probe, _ = self._run_db_wizard(
            [*self._MYSQL_ANSWERS, "x1", "x2", "x3", _SAVE_ANYWAY],
            ws_name="wizard_db_lockout",
            probe_results=[auth, auth, auth],
        )
        self.assertEqual(probe.call_count, 3)
        self.assertIn("Check the username and password.", out)

    def test_20_wizard_decline_permission_and_driver_missing_give_clear_next_steps(self) -> None:
        from rollback_control.storage.errors import StorageConnectionError
        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        missing_db = ProbeResult(ProbeStatus.DATABASE_MISSING, "(1049, 'Unknown database')")
        grant_sql = "GRANT ALL PRIVILEGES ON `rollback_control_db`.* TO 'amitd'@'localhost';"

        out, _, _, create = self._run_db_wizard(
            [*self._MYSQL_ANSWERS, "pw", "n", _SAVE_ANYWAY], ws_name="wizard_db_decline", probe_results=[missing_db]
        )
        create.assert_not_called()
        self.assertIn("Database not created. Create it yourself", out)
        self.assertIn("CREATE DATABASE IF NOT EXISTS `rollback_control_db` CHARACTER SET utf8mb4;", out)
        self.assertIn(grant_sql, out)

        try:
            raise StorageConnectionError("Could not create MySQL database") from Exception(1044, "Access denied")
        except StorageConnectionError as denied:
            permission_error = denied
        out, _, _, create = self._run_db_wizard(
            [*self._MYSQL_ANSWERS, "pw", "y", _SAVE_ANYWAY],
            ws_name="wizard_db_denied",
            probe_results=[missing_db],
            create=permission_error,
        )
        create.assert_called_once()
        self.assertIn("[PERMISSION DENIED] User 'amitd' may not create databases on localhost.", out)
        self.assertIn(grant_sql, out)

        # Offline build without drivers: no password is asked for (answers stop after the save) and nothing connects.
        out, _, probe, _ = self._run_db_wizard(
            list(self._MYSQL_ANSWERS), ws_name="wizard_db_nodriver", probe_results=[], missing=["pymysql"]
        )
        probe.assert_not_called()
        self.assertIn("[DRIVER MISSING] The MySQL driver package(s) are not installed: pymysql.", out)
        self.assertIn("offline build", out)

    def test_21_session_choice_beats_environment_and_forget_falls_back_to_environment(self) -> None:
        from rollback_control.runtime_config import (
            forget_session_db_passwords,
            load_runtime_bundle,
            remember_session_db_password,
            resolve_runtime_storage_config,
        )

        _, rt_file, _, _ = self._run_db_wizard(
            list(self._MYSQL_ANSWERS), ws_name="wizard_db_session", probe_results=[], missing=["pymysql"]
        )
        bundle = load_runtime_bundle(explicit_runtime=rt_file)
        with mock.patch.dict(os.environ, {}, clear=False):
            for var in _DB_ENV_VARS:
                os.environ.pop(var, None)
            try:
                self.assertIsNone(resolve_runtime_storage_config(bundle).password)
                remember_session_db_password(resolve_runtime_storage_config(bundle), "from-session")
                self.assertEqual(resolve_runtime_storage_config(bundle).password, "from-session")
                self.assertNotIn("from-session", "".join(os.environ.values()))  # never exported to child processes
                os.environ["ROLLBACK_CONTROL_DB_PASSWORD"] = "from-env"
                # The password the user confirmed in this console session wins over the stored variable...
                self.assertEqual(resolve_runtime_storage_config(bundle).password, "from-session")
            finally:
                forget_session_db_passwords()
            # ...and once the session ends the environment variable applies again.
            self.assertEqual(resolve_runtime_storage_config(bundle).password, "from-env")
            os.environ.pop("ROLLBACK_CONTROL_DB_PASSWORD", None)
            self.assertIsNone(resolve_runtime_storage_config(bundle).password)

    def test_22_wizard_names_the_stored_password_source_and_lets_user_keep_or_replace_it(self) -> None:
        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        ok = ProbeResult(ProbeStatus.OK, "", 18)
        auth = ProbeResult(ProbeStatus.AUTH_FAILED, "(1045, 'Access denied')")

        # [1] continue with ROLLBACK_CONTROL_DB_PASSWORD: no password typed, the value is never echoed.
        out, _, probe, _ = self._run_db_wizard(
            [*self._MYSQL_ANSWERS, "3", "1"],  # invalid choice re-asked
            ws_name="wizard_env_keep",
            probe_results=[ok],
            env={"ROLLBACK_CONTROL_DB_PASSWORD": "env-secret"},
        )
        self.assertIn(
            "[PASSWORD FOUND] A password for MySQL user 'amitd' on localhost is already available on this system: "
            "environment variable ROLLBACK_CONTROL_DB_PASSWORD.",
            out,
        )
        self.assertIn("[1] Continue with this password", out)
        self.assertIn("[INVALID INPUT] '3' — enter 1 to continue", out)
        self.assertEqual([c.args[0].password for c in probe.call_args_list], ["env-secret"])
        self.assertNotIn("env-secret", out)

        # [2] enter a different password: MYSQL_PWD is reported as the source and left untouched.
        out, _, probe, _ = self._run_db_wizard(
            [*self._MYSQL_ANSWERS, "2", "typed-new"],
            ws_name="wizard_env_replace",
            probe_results=[ok],
            env={"MYSQL_PWD": "mysql-secret"},
        )
        self.assertIn("already available on this system: environment variable MYSQL_PWD.", out)
        self.assertEqual([c.args[0].password for c in probe.call_args_list], ["typed-new"])
        self.assertNotIn("mysql-secret", out)

        # A rejected stored password is reported by source and never offered again.
        out, _, probe, _ = self._run_db_wizard(
            [*self._MYSQL_ANSWERS, "", "typed-right"],  # Enter = [1], rejected, then the typed password
            ws_name="wizard_env_rejected",
            probe_results=[auth, ok],
            env={"ROLLBACK_CONTROL_DB_PASSWORD": "env-wrong"},
        )
        self.assertIn("with the password from environment variable ROLLBACK_CONTROL_DB_PASSWORD", out)
        self.assertEqual(out.count("[PASSWORD FOUND]"), 1)
        self.assertEqual([c.args[0].password for c in probe.call_args_list], ["env-wrong", "typed-right"])

    def test_23_lookup_order_is_password_env_then_client_variable_env_before_dotenv(self) -> None:
        from rollback_control.runtime_config import (
            load_runtime_bundle,
            lookup_db_password,
            resolve_runtime_storage_config,
        )

        _, rt_file, _, _ = self._run_db_wizard(
            list(self._MYSQL_ANSWERS), ws_name="wizard_lookup", probe_results=[], missing=["pymysql"]
        )
        bundle = load_runtime_bundle(explicit_runtime=rt_file)
        dotenv = rt_file.parent / ".env"
        with mock.patch.dict(os.environ, {}, clear=False):
            for var in _DB_ENV_VARS:
                os.environ.pop(var, None)
            cfg = resolve_runtime_storage_config(bundle)
            self.assertEqual(lookup_db_password(bundle, cfg), (None, None))
            dotenv.write_text("MYSQL_PWD=dot-mysql\n", encoding="utf-8")
            self.assertEqual(lookup_db_password(bundle, cfg), ("dot-mysql", f"MYSQL_PWD in {dotenv}"))
            os.environ["MYSQL_PWD"] = "env-mysql"
            self.assertEqual(lookup_db_password(bundle, cfg), ("env-mysql", "environment variable MYSQL_PWD"))
            dotenv.write_text("ROLLBACK_CONTROL_DB_PASSWORD=dot-rc\n", encoding="utf-8")
            self.assertEqual(lookup_db_password(bundle, cfg), ("dot-rc", f"ROLLBACK_CONTROL_DB_PASSWORD in {dotenv}"))
            os.environ["ROLLBACK_CONTROL_DB_PASSWORD"] = "env-rc"
            self.assertEqual(
                lookup_db_password(bundle, cfg), ("env-rc", "environment variable ROLLBACK_CONTROL_DB_PASSWORD")
            )

    def test_24_menu_commands_ask_once_per_session_then_reuse_the_verified_password(self) -> None:
        from rollback_control import runtime_config

        cases = {
            # No stored password: the first [2] asks and verifies, the second [2] reuses it silently.
            "typed": ([*self._MYSQL_ANSWERS, _SAVE_ANYWAY, "2", "pw-typed", "2"], {}, "pw-typed"),
            # Stored password: the first [2] names its source and asks to confirm; the second [2] does not ask.
            "env_confirmed": (
                [*self._MYSQL_ANSWERS, _SAVE_ANYWAY, "2", "1", "2"], {"ROLLBACK_CONTROL_DB_PASSWORD": "env-pw"}, "env-pw",
            ),
            # PostgreSQL behaves the same way, with PGPASSWORD as its client-standard fallback variable.
            "postgresql_pgpassword": ([*self._PG_ANSWERS, _SAVE_ANYWAY, "2", "1", "2"], {"PGPASSWORD": "pg-pw"}, "pg-pw"),
        }
        for name, (answers, env, expected) in cases.items():
            with self.subTest(name):
                probe, engine_passwords, out = self._run_menu_with_fake_mysql(answers, env, ws_name=f"menu_reuse_{name}")
                label = "PostgreSQL" if name.startswith("postgresql") else "MySQL"
                probe.assert_called_once()  # verified once for the whole session
                self.assertEqual(probe.call_args.args[0].password, expected)
                self.assertEqual(engine_passwords, [expected, expected])  # both [2] runs used the verified password
                self.assertEqual(out.count(f"[CONNECTED] {label} login verified"), 1)
                if env:
                    self.assertIn(f"environment variable {next(iter(env))}.", out)
                self.assertEqual(out.count("[PASSWORD FOUND]"), 1 if env else 0)
                self.assertNotIn(expected, out)
                self.assertEqual(runtime_config._SESSION_DB_PASSWORDS, {})

    def test_25_wizard_enter_accepts_defaults_and_reconfiguring_prefills_saved_values(self) -> None:
        exe_dir = self.tmp_path / "wizard_prefill"
        exe_dir.mkdir()
        os.chdir(exe_dir)
        frozen_env = {"ROLLBACK_CONTROL_ASSUME_FROZEN": "1", "ROLLBACK_CONTROL_BINARY_DIR": str(exe_dir)}
        rt_file = exe_dir / "runtime.json"
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True

        def session(answers: list[str]) -> list[str]:
            """Run one console session; return every prompt shown (so bracketed defaults can be checked)."""
            prompts: list[str] = []
            it = iter(answers)

            def fake_input(prompt: str = "") -> str:
                prompts.append(prompt)
                return next(it)

            with (
                mock.patch("sys.stdin", fake_stdin),
                mock.patch("builtins.input", side_effect=fake_input),
                mock.patch.object(cli_module, "missing_storage_drivers", return_value=["pymysql"]),
            ):
                rc, _, err = self._run_cli([], frozen_env)
            self.assertEqual(rc, 0, err)
            return prompts

        def storage_fields() -> tuple[object, ...]:
            s = self._storage_of(rt_file)
            return (s["backend"], s["host"], s["port"], s["database"], s["username"], s["ssl_mode"], s["trace_sink"])

        session(["Q"])  # bootstrap the workspace (memory backend)

        # 1. First-time MySQL setup, Enter on every question: the generic bracketed defaults are saved.
        prompts = session(["9", "4", "", "", "", "", "", "", "y", _SAVE_ANYWAY, "Q"])
        for expected in ("Database host [localhost]: ", "Database port [3306]: ", "Database name [rollback_control]: ",
                         "Database username [rollback_user]: "):
            self.assertIn(expected, prompts)
        self.assertEqual(storage_fields(), ("mysql", "localhost", 3306, "rollback_control", "rollback_user", "prefer", "auto"))

        # 2. Typed answers replace the defaults and are saved.
        session(["9", "4", "127.0.0.1", "3307", "rollback_control_db", "amitd", "require", "both", "y", _SAVE_ANYWAY, "y", "Q"])
        saved = ("mysql", "127.0.0.1", 3307, "rollback_control_db", "amitd", "require", "both")
        self.assertEqual(storage_fields(), saved)

        # 3. Re-configuring MySQL offers the saved values; Enter on every question keeps them exactly.
        prompts = session(["9", "4", "", "", "", "", "", "", "y", _SAVE_ANYWAY, "Q"])
        for expected in ("Database host [127.0.0.1]: ", "Database port [3307]: ", "Database name [rollback_control_db]: ",
                         "Database username [amitd]: "):
            self.assertIn(expected, prompts)
        self.assertTrue(any(p.endswith("[require]: ") for p in prompts))
        self.assertTrue(any(p.startswith("Trace storage") and p.endswith("[both]: ") for p in prompts))
        self.assertEqual(storage_fields(), saved)

        # 4. Switching backend offers that backend's generic defaults, not the MySQL values.
        prompts = session(["9", "3", "", "", "", "", "", "", "n", "Q"])  # PostgreSQL, then discard
        self.assertIn("Database port [5432]: ", prompts)
        self.assertIn("Database name [rollback_control]: ", prompts)
        self.assertIn("Database username [rollback_user]: ", prompts)
        self.assertEqual(storage_fields(), saved)

        # 5. SQLite: a saved file path is offered again, and its trace setting is kept.
        session(["9", "2", "./data/rc.db", "y", "y", "Q"])
        prompts = session(["9", "2", "", "y", "Q"])
        self.assertIn("SQLite DB file path [./data/rc.db]: ", prompts)
        self.assertEqual(self._storage_of(rt_file)["sqlite_file"], "./data/rc.db")

        # 6. PostgreSQL follows the same rules: first time generic (port 5432), then the saved values.
        prompts = session(["9", "3", "", "", "", "", "", "", "y", _SAVE_ANYWAY, "y", "Q"])
        self.assertIn("Database port [5432]: ", prompts)
        self.assertEqual(storage_fields(), ("postgresql", "localhost", 5432, "rollback_control", "rollback_user", "prefer", "auto"))
        session(["9", "3", "pg.local", "6543", "rc_pg", "amitd", "verify-full", "both", "y", _SAVE_ANYWAY, "y", "Q"])
        pg_saved = ("postgresql", "pg.local", 6543, "rc_pg", "amitd", "verify-full", "both")
        self.assertEqual(storage_fields(), pg_saved)
        prompts = session(["9", "3", "", "", "", "", "", "", "y", _SAVE_ANYWAY, "Q"])
        for expected in ("Database host [pg.local]: ", "Database port [6543]: ", "Database name [rc_pg]: ",
                         "Database username [amitd]: "):
            self.assertIn(expected, prompts)
        self.assertEqual(storage_fields(), pg_saved)

    def test_26_postgresql_wizard_matches_mysql_password_confirm_create_and_prefill(self) -> None:
        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        missing_db = ProbeResult(ProbeStatus.DATABASE_MISSING, 'database "rollback_control_db" does not exist')
        out, rt_file, probe, create = self._run_db_wizard(
            [*self._PG_ANSWERS, "1", "y"],  # continue with PGPASSWORD, y = create the database
            ws_name="wizard_pg_create",
            probe_results=[missing_db, ProbeResult(ProbeStatus.OK, "", 18)],
            env={"PGPASSWORD": "pg-secret"},
        )
        self.assertIn("Testing the PostgreSQL connection to amitd@localhost:5432/rollback_control_db", out)
        self.assertIn("already available on this system: environment variable PGPASSWORD.", out)
        self.assertIn("[DATABASE NOT FOUND] Database 'rollback_control_db' does not exist on localhost:5432.", out)
        self.assertIn("[CREATED] Database 'rollback_control_db' created on localhost:5432.", out)
        self.assertIn("[CONNECTED] PostgreSQL database 'rollback_control_db' on localhost:5432 is ready (18 tables).", out)
        create.assert_called_once()
        self.assertEqual(create.call_args.args[0].backend, "postgresql")
        self.assertEqual([c.args[0].password for c in probe.call_args_list], ["pg-secret", "pg-secret"])
        self.assertNotIn("pg-secret", out + rt_file.read_text(encoding="utf-8-sig"))
        storage = self._storage_of(rt_file)
        self.assertEqual((storage["backend"], storage["port"], storage["database"]), ("postgresql", 5432, "rollback_control_db"))

        # Declining shows PostgreSQL's own manual SQL.
        out, _, _, create = self._run_db_wizard(
            [*self._PG_ANSWERS, "pw", "n", _SAVE_ANYWAY], ws_name="wizard_pg_decline", probe_results=[missing_db]
        )
        create.assert_not_called()
        self.assertIn('CREATE DATABASE "rollback_control_db" OWNER "amitd";', out)

        # Offline build: the PostgreSQL driver is named and no password is asked for.
        out, _, probe, _ = self._run_db_wizard(
            list(self._PG_ANSWERS), ws_name="wizard_pg_nodriver", probe_results=[], missing=["psycopg"]
        )
        probe.assert_not_called()
        self.assertIn("[DRIVER MISSING] The PostgreSQL driver package(s) are not installed: psycopg.", out)

    def test_27_sqlite_wizard_creates_the_file_once_then_reuses_it_with_data_intact(self) -> None:
        import sqlite3

        # Real SQLite end to end (zero dependencies): no password, no server, file created on demand.
        rc, out, err, rt_file, _ = self._run_storage_wizard(["2", "./data/rc.db", "y"], ws_name="wizard_sqlite_ready")
        self.assertEqual(rc, 0, err)
        db_file = rt_file.parent / "data" / "rc.db"
        self.assertIn(f"Preparing the SQLite database file {db_file} ...", out)
        self.assertIn("[CREATED] SQLite database file created with 20 tables.", out)
        self.assertNotIn("Password", out)
        with contextlib.closing(sqlite3.connect(db_file)) as conn:
            conn.execute("CREATE TABLE user_marker (note TEXT)")
            conn.execute("INSERT INTO user_marker VALUES ('keep me')")
            conn.commit()

        # Re-running [9] on the same file: Enter keeps the path, the file is reused and nothing is dropped.
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        frozen_env = {"ROLLBACK_CONTROL_ASSUME_FROZEN": "1", "ROLLBACK_CONTROL_BINARY_DIR": str(rt_file.parent)}
        with mock.patch("sys.stdin", fake_stdin), mock.patch("builtins.input", side_effect=["9", "2", "", "y", "Q"]):
            rc, out, err = self._run_cli([], frozen_env)
        self.assertEqual(rc, 0, err)
        self.assertIn("[FOUND] Existing SQLite database file reused; existing data is preserved (21 tables).", out)
        with contextlib.closing(sqlite3.connect(db_file)) as conn:
            self.assertEqual(conn.execute("SELECT note FROM user_marker").fetchall(), [("keep me",)])

        # A path that cannot be created is reported clearly instead of crashing the console.
        blocker = rt_file.parent / "not_a_folder"
        blocker.write_text("file, not a folder", encoding="utf-8")
        with mock.patch("sys.stdin", fake_stdin), mock.patch(
            "builtins.input", side_effect=["9", "2", "./not_a_folder/rc.db", "y", "3", "Q"]
        ):
            rc, out, err = self._run_cli([], frozen_env)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", err)
        self.assertIn("[NOT READY] Could not open SQLite database file", out)

    def test_28_trace_prompt_has_no_duplicate_db_choice_and_confirmations_need_explicit_y_or_n(self) -> None:
        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        prompts: list[str] = []
        answers = iter([
            "9", "4", "", "", "rollback_control_db", "amitd", "",
            "foo", "disk", "DB",    # unknown / disk-only rejected; 'db' (any case) accepted as its equivalent 'auto'
            "", "maybe", "Y",       # Enter is no longer an implicit yes; any-case y/yes accepted
            "pw", "", "yes",        # create-database question also needs an explicit answer
            "Q",
        ])

        def fake_input(prompt: str = "") -> str:
            prompts.append(prompt)
            return next(answers)

        exe_dir = self.tmp_path / "wizard_prompts"
        exe_dir.mkdir()
        os.chdir(exe_dir)
        frozen_env = {"ROLLBACK_CONTROL_ASSUME_FROZEN": "1", "ROLLBACK_CONTROL_BINARY_DIR": str(exe_dir)}
        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        probe = mock.Mock(side_effect=[
            ProbeResult(ProbeStatus.DATABASE_MISSING, "(1049, 'Unknown database')"),
            ProbeResult(ProbeStatus.OK, "", 18),
        ])
        with (
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=fake_input),
            mock.patch.object(cli_module, "missing_storage_drivers", return_value=[]),
            mock.patch.object(cli_module, "probe_database", probe),
            mock.patch.object(cli_module, "create_database_if_missing", return_value=True),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            for var in _DB_ENV_VARS:
                os.environ.pop(var, None)
            rc, out, err = self._run_cli([], frozen_env)
        self.assertEqual(rc, 0, err)

        trace_prompts = [p for p in prompts if p.startswith("Trace storage")]
        self.assertEqual(trace_prompts[0], "Trace storage (auto=DB only / both=DB+disk) [auto]: ")
        self.assertTrue(all("db=" not in p and "disk=" not in p for p in prompts))
        self.assertIn("[INVALID INPUT] 'foo' — trace storage must be auto (database only) or both (database + disk).", out)
        self.assertIn("[INVALID INPUT] 'disk' — disk-only storage is not available when a database is configured;", out)
        self.assertEqual(self._storage_of(exe_dir / "runtime.json")["trace_sink"], "auto")

        self.assertEqual(prompts.count("Save these settings to runtime.json? [y/n]: "), 3)
        self.assertEqual(out.count("[INVALID INPUT] Please answer y (save) or n (discard)."), 2)
        self.assertTrue(all("[Y/n]" not in p for p in prompts))
        create_prompts = [p for p in prompts if p.startswith("Create database")]
        self.assertEqual(len(create_prompts), 2)
        self.assertTrue(create_prompts[0].endswith("[y/n]: "))
        self.assertIn("[INVALID INPUT] Please answer y (yes) or n (no).", out)
        self.assertIn("[CREATED] Database 'rollback_control_db'", out)

        # A trace_sink of 'db' saved earlier (by hand or --trace-sink) is offered as its equivalent [auto].
        from rollback_control.storage.protocol import StorageConfig

        saved_db = StorageConfig(backend="mysql", trace_sink="db")
        self.assertEqual(cli_module._server_wizard_defaults(saved_db, "mysql")["trace_sink"], "auto")
        self.assertEqual(cli_module._server_wizard_defaults(StorageConfig(backend="mysql", trace_sink="both"), "mysql")["trace_sink"], "both")
        # 'disk' (valid in runtime.json / --trace-sink) is not a wizard choice for a database: offered as [auto].
        saved_disk = StorageConfig(backend="postgresql", trace_sink="disk")
        self.assertEqual(cli_module._server_wizard_defaults(saved_disk, "postgresql")["trace_sink"], "auto")

    def test_29_doctor_and_validate_config_warn_but_pass_when_a_database_keeps_traces_only_on_disk(self) -> None:
        from rollback_control.runtime_config import apply_runtime_storage_settings

        exe_dir = self.tmp_path / "trace_warning"
        exe_dir.mkdir()
        os.chdir(exe_dir)
        rc, _, err = self._run_cli(["init", "--dir", str(exe_dir / "input"), "--out-dir", str(exe_dir / "output")])
        self.assertEqual(rc, 0, err)
        rt_file = exe_dir / "runtime.json"

        class _FakeEngine:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *exc: object) -> None:
                return None

            def health_check(self) -> dict[str, object]:
                return {"backend": "mysql", "table_count": 18, "latency_ms": 1.0}

        server = {"host": "localhost", "database": "rollback_control_db", "username": "amitd"}
        cases = [
            ({"backend": "mysql", "trace_sink": "disk", **server}, "mysql"),
            ({"backend": "postgresql", "trace_sink": "disk", **server}, "postgresql"),
            ({"backend": "mysql", "trace_sink": "auto", **server}, None),
            ({"backend": "mysql", "trace_sink": "both", **server}, None),
            ({"backend": "postgresql", "trace_sink": "db", **server}, None),
            ({"backend": "sqlite", "sqlite_file": "./output/rc.db", "trace_sink": "disk"}, None),
            ({"backend": "memory", "trace_sink": "disk"}, None),
        ]
        for settings, warned_backend in cases:
            with self.subTest(settings["backend"] + "/" + settings["trace_sink"]):
                apply_runtime_storage_settings(rt_file, **settings)
                rc_v, out_v, err_v = self._run_cli(["--runtime", str(rt_file), "validate-config"])
                with mock.patch.object(cli_module, "create_storage_engine", return_value=_FakeEngine()):
                    rc_d, out_d, err_d = self._run_cli(["--runtime", str(rt_file), "doctor"])
                # Advisory only: both commands still succeed with their usual final status line.
                self.assertEqual((rc_v, rc_d), (0, 0), err_v + err_d)
                self.assertIn("CONFIGURATION STATUS: VALID. READY FOR EXECUTION.", out_v)
                self.assertIn("SYSTEM HEALTH: ALL CHECKS OPERATIONAL. READY FOR EVALUATION.", out_d)
                for out in (out_v, out_d):
                    if warned_backend:
                        self.assertIn(
                            "[WARN] Trace Storage:      run reports are written only to output/ although a "
                            f"{warned_backend} database is configured.",
                            out,
                        )
                        self.assertIn('Set storage.trace_sink to "auto" (database) or "both"', out)
                    else:
                        self.assertNotIn("[WARN] Trace Storage", out)

    def test_30_trace_storage_rules_are_identical_for_postgresql_and_mysql(self) -> None:
        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        # One prompt and one parser serve both backends (input() is mocked, so prompts are not in the output).
        self.assertEqual(cli_module._SERVER_TRACE_SINK_PROMPT, "Trace storage (auto=DB only / both=DB+disk)")
        self.assertEqual(cli_module._SERVER_TRACE_SINKS, ("auto", "both"))
        for typed, saved_as in (("auto", "auto"), ("BOTH", "both"), ("db", "auto")):
            self.assertEqual(cli_module._parse_db_trace_sink(typed), saved_as)
        with self.assertRaisesRegex(ValueError, "disk-only storage is not available"):
            cli_module._parse_db_trace_sink("disk")

        for sel, backend, label in (("3", "postgresql", "PostgreSQL"), ("4", "mysql", "MySQL")):
            with self.subTest(backend):
                out, rt_file, _, _ = self._run_db_wizard(
                    # trace storage: 'disk' rejected and re-asked, then 'both' accepted; then save, then password
                    [sel, "", "", "rollback_control_db", "amitd", "", "disk", "both", "y", "pw"],
                    ws_name=f"trace_rules_{backend}",
                    probe_results=[ProbeResult(ProbeStatus.OK, "", 18)],
                )
                self.assertIn("[INVALID INPUT] 'disk' — disk-only storage is not available when a database is configured;", out)
                self.assertIn(f"New storage settings: {backend} (amitd@localhost:", out)
                self.assertIn(f"[CONNECTED] {label} database 'rollback_control_db'", out)
                saved = self._storage_of(rt_file)
                self.assertEqual((saved["backend"], saved["trace_sink"]), (backend, "both"))

                # Saved 'both' is offered back as [both]; a hand-set 'disk' is offered as [auto].
                from rollback_control.storage.protocol import StorageConfig

                for stored, offered in (("both", "both"), ("auto", "auto"), ("disk", "auto"), ("db", "auto")):
                    cfg = StorageConfig(backend=backend, trace_sink=stored)
                    self.assertEqual(cli_module._server_wizard_defaults(cfg, backend)["trace_sink"], offered)
                # Advisory warning, shared by doctor and validate-config, names this backend.
                warning = cli_module._trace_storage_warning(StorageConfig(backend=backend, trace_sink="disk"))
                self.assertIsNotNone(warning)
                self.assertIn(f"although a {backend} database is configured", str(warning))
                for sink in ("auto", "both", "db"):
                    self.assertIsNone(cli_module._trace_storage_warning(StorageConfig(backend=backend, trace_sink=sink)))

    def test_31_installed_drivers_are_used_as_is_and_nothing_is_ever_installed(self) -> None:
        import subprocess
        import types

        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        installed = {
            "mysql": {"pymysql": types.ModuleType("pymysql"), "cryptography": types.ModuleType("cryptography")},
            "postgresql": {"psycopg": types.ModuleType("psycopg")},
        }
        real_popen = subprocess.Popen
        for sel, backend, label in (("4", "mysql", "MySQL"), ("3", "postgresql", "PostgreSQL")):
            with self.subTest(backend):
                started: list[str] = []

                def recording_popen(args: object, *a: object, _started: list[str] = started, **kw: object) -> object:
                    _started.append(str(args))
                    return real_popen(args, *a, **kw)  # type: ignore[call-overload]

                with (
                    # The real driver check (missing_storage_drivers) runs and finds the drivers installed.
                    mock.patch.dict(sys.modules, installed[backend]),
                    mock.patch.object(cli_module, "probe_database", return_value=ProbeResult(ProbeStatus.OK, "", 18)),
                    mock.patch.object(cli_module, "create_database_if_missing") as create,
                    mock.patch.object(subprocess, "Popen", side_effect=recording_popen),
                    mock.patch.dict(os.environ, {}, clear=False),
                ):
                    for var in _DB_ENV_VARS:
                        os.environ.pop(var, None)
                    rc, out, err, _, _ = self._run_storage_wizard(
                        [sel, "", "", "rollback_control_db", "amitd", "", "", "y", "pw"], ws_name=f"drivers_present_{backend}"
                    )
                self.assertEqual(rc, 0, err)
                self.assertIn(f"[CONNECTED] {label} database 'rollback_control_db'", out)
                self.assertNotIn("[DRIVER MISSING]", out)
                self.assertNotIn("pip install", out)
                create.assert_not_called()
                self.assertFalse([cmd for cmd in started if "pip" in cmd.lower()], started)

    def test_32_database_specific_shared_and_client_password_variables_for_mysql_and_postgresql(self) -> None:
        import dataclasses

        from rollback_control.runtime_config import (
            db_password_variable_names,
            load_runtime_bundle,
            lookup_db_password,
            resolve_runtime_storage_config,
        )

        cases = (
            # backend, wizard answers, missing driver (skips the connection test), own fallback, other's fallback
            ("mysql", self._MYSQL_ANSWERS, "pymysql", "MYSQL_PWD", "PGPASSWORD"),
            ("postgresql", self._PG_ANSWERS, "psycopg", "PGPASSWORD", "MYSQL_PWD"),
        )
        for backend, answers, driver, own, other in cases:
            with self.subTest(backend):
                _, rt_file, _, _ = self._run_db_wizard(
                    list(answers), ws_name=f"pw_vars_{backend}", probe_results=[], missing=[driver]
                )
                bundle = load_runtime_bundle(explicit_runtime=rt_file)
                with mock.patch.dict(os.environ, {}, clear=False):
                    for var in _DB_ENV_VARS:
                        os.environ.pop(var, None)
                    cfg = resolve_runtime_storage_config(bundle)
                    self.assertEqual(cfg.backend, backend)
                    self.assertEqual(cfg.password_env, "ROLLBACK_CONTROL_DB_PASSWORD")
                    own_specific = f"ROLLBACK_CONTROL_DB_PASSWORD_{backend.upper()}"
                    other_specific = (
                        "ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL" if backend == "mysql" else "ROLLBACK_CONTROL_DB_PASSWORD_MYSQL"
                    )
                    self.assertEqual(
                        db_password_variable_names(cfg),
                        [own_specific, "ROLLBACK_CONTROL_DB_PASSWORD", own],
                    )

                    # The other database's variables are never used.
                    os.environ[other] = "other-client-secret"
                    os.environ[other_specific] = "other-specific-secret"
                    self.assertEqual(lookup_db_password(bundle, cfg), (None, None))
                    # This database's own client variable is the last fallback...
                    os.environ[own] = "own-client-secret"
                    self.assertEqual(lookup_db_password(bundle, cfg), ("own-client-secret", f"environment variable {own}"))
                    # ...the shared ROLLBACK_CONTROL_DB_PASSWORD beats it...
                    os.environ["ROLLBACK_CONTROL_DB_PASSWORD"] = "shared-secret"
                    self.assertEqual(
                        lookup_db_password(bundle, cfg),
                        ("shared-secret", "environment variable ROLLBACK_CONTROL_DB_PASSWORD"),
                    )
                    # ...and the database-specific variable beats both, in .env as well as in the environment.
                    dotenv = rt_file.parent / ".env"
                    dotenv.write_text(f"{own_specific}=dotenv-specific\n", encoding="utf-8")
                    self.assertEqual(lookup_db_password(bundle, cfg), ("dotenv-specific", f"{own_specific} in {dotenv}"))
                    os.environ[own_specific] = "specific-secret"
                    self.assertEqual(
                        lookup_db_password(bundle, cfg), ("specific-secret", f"environment variable {own_specific}")
                    )
                    # The full resolver (used by every command) picks the same value.
                    self.assertEqual(resolve_runtime_storage_config(bundle).password, "specific-secret")

                    # A custom storage.password_env name is checked before everything else.
                    custom_cfg = dataclasses.replace(cfg, password_env="MY_TEAM_DB_SECRET")
                    self.assertEqual(db_password_variable_names(custom_cfg)[:2], ["MY_TEAM_DB_SECRET", own_specific])
                    os.environ["MY_TEAM_DB_SECRET"] = "custom-secret"
                    self.assertEqual(
                        lookup_db_password(bundle, custom_cfg), ("custom-secret", "environment variable MY_TEAM_DB_SECRET")
                    )
                    dotenv.unlink()

                # Menu [9]: the database-specific variable is announced by name and, with [1], used to connect;
                # the shared variable (holding the other database's password here) is ignored.
                from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

                out, _, probe, _ = self._run_db_wizard(
                    [*answers, "1"],
                    ws_name=f"pw_vars_menu_{backend}",
                    probe_results=[ProbeResult(ProbeStatus.OK, "", 18)],
                    env={own_specific: f"{backend}-password", "ROLLBACK_CONTROL_DB_PASSWORD": "shared-other-password"},
                )
                self.assertIn(f"is already available on this system: environment variable {own_specific}.", out)
                self.assertEqual([c.args[0].password for c in probe.call_args_list], [f"{backend}-password"])
                self.assertNotIn(f"{backend}-password", out)

    def test_33_menu_started_with_runtime_local_json_saves_there_and_leaves_runtime_json_untouched(self) -> None:
        # Developer workflow: personal settings in a gitignored runtime.local.json, the tracked runtime.json
        # stays on the in-memory default. Menu [9] must edit (and name) the file the console was started with.
        _, _, _, tracked, before = self._run_storage_wizard(["C"], ws_name="local_runtime_ws")  # bootstrap only
        local = tracked.with_name("runtime.local.json")
        local.write_bytes(before)
        prompts: list[str] = []
        answers = iter(["9", *self._MYSQL_ANSWERS, _SAVE_ANYWAY, "Q"])

        def fake_input(prompt: str = "") -> str:
            prompts.append(prompt)
            return next(answers)

        fake_stdin = mock.MagicMock()
        fake_stdin.isatty.return_value = True
        with (
            mock.patch.object(cli_module, "missing_storage_drivers", return_value=["pymysql"]),
            mock.patch("sys.stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=fake_input),
        ):
            rc, out, err = self._run_cli(["--runtime", str(local)])
        self.assertEqual(rc, 0, err)
        self.assertIn("Save these settings to runtime.local.json? [y/n]: ", prompts)
        self.assertIn(f"Updated {local} to mysql (amitd@localhost:3306/rollback_control_db", out)
        self.assertEqual(self._storage_of(local)["backend"], "mysql")
        self.assertEqual(tracked.read_bytes(), before, "the tracked runtime.json must not change")

    def test_34_restart_hint_when_password_variable_is_saved_but_not_visible_to_this_process(self) -> None:
        import dataclasses

        from rollback_control import runtime_config
        from rollback_control.storage.protocol import StorageConfig
        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        mysql = StorageConfig(backend="mysql", host="localhost", port=3306, database="rc", username="amitd")
        postgres = dataclasses.replace(mysql, backend="postgresql", port=5432)
        saved = {"ROLLBACK_CONTROL_DB_PASSWORD_MYSQL"}
        with mock.patch.dict(os.environ, {}, clear=False):
            for var in _DB_ENV_VARS:
                os.environ.pop(var, None)
            with mock.patch.object(runtime_config, "_saved_windows_variable_names", return_value=saved):
                hint = runtime_config.password_variable_restart_hint(mysql)
                self.assertIsNotNone(hint)
                assert hint is not None
                self.assertIn("ROLLBACK_CONTROL_DB_PASSWORD_MYSQL is saved in your Windows settings", hint)
                self.assertIn("Close and reopen", hint)
                # The other database's variable never triggers the hint; nor does in-memory storage.
                self.assertIsNone(runtime_config.password_variable_restart_hint(postgres))
                self.assertIsNone(runtime_config.password_variable_restart_hint(StorageConfig(backend="memory")))
                # Once the process can see the variable there is nothing to restart for.
                os.environ["ROLLBACK_CONTROL_DB_PASSWORD_MYSQL"] = "visible"
                self.assertIsNone(runtime_config.password_variable_restart_hint(mysql))
                os.environ.pop("ROLLBACK_CONTROL_DB_PASSWORD_MYSQL")

        # Menu [9]: the note appears before the password prompt, and typing the password still works.
        with mock.patch.object(runtime_config, "_saved_windows_variable_names", return_value=saved):
            out, _, probe, _ = self._run_db_wizard(
                [*self._MYSQL_ANSWERS, "typed-pw"],
                ws_name="restart_hint_ws",
                probe_results=[ProbeResult(ProbeStatus.OK, "", 18)],
            )
        self.assertIn("[NOTE] ROLLBACK_CONTROL_DB_PASSWORD_MYSQL is saved in your Windows settings", out)
        self.assertNotIn("[PASSWORD FOUND]", out)
        self.assertEqual([c.args[0].password for c in probe.call_args_list], ["typed-pw"])

        # The real registry reader (setUp stubs it): names only, upper-cased; nothing on macOS / Linux.
        with mock.patch.object(runtime_config.sys, "platform", "darwin"):
            self.assertEqual(_REAL_SAVED_WINDOWS_VARIABLE_NAMES(), set())
        if sys.platform == "win32":
            names = _REAL_SAVED_WINDOWS_VARIABLE_NAMES()
            self.assertIn("PATH", names)  # always present in the Windows system environment
            self.assertTrue(all(name == name.upper() for name in names))

    def _run_menu_with_fake_mysql(
        self, answers: list[str], env: dict[str, str], *, ws_name: str
    ) -> tuple[mock.Mock, list[str | None], str]:
        """Run the console with a fake MySQL server; the [9] wizard sees no driver, later commands do."""
        from rollback_control.storage.provisioning import ProbeResult, ProbeStatus

        engine_passwords: list[str | None] = []

        class _FakeEngine:
            def __init__(self, cfg: object) -> None:
                engine_passwords.append(getattr(cfg, "password", None))

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *exc: object) -> None:
                return None

            def health_check(self) -> dict[str, object]:
                return {"backend": "mysql", "table_count": 18, "latency_ms": 1.0}

        driver_checks = iter([["pymysql"]])
        probe = mock.Mock(return_value=ProbeResult(ProbeStatus.OK, "", 18))
        with (
            mock.patch.object(cli_module, "missing_storage_drivers", side_effect=lambda _b: next(driver_checks, [])),
            mock.patch.object(cli_module, "probe_database", probe),
            mock.patch.object(cli_module, "create_storage_engine", side_effect=lambda cfg, **_: _FakeEngine(cfg)),
            mock.patch.dict(os.environ, {}, clear=False),
        ):
            for var in _DB_ENV_VARS:
                os.environ.pop(var, None)
            os.environ.update(env)
            rc, out, err, _, _ = self._run_storage_wizard(answers, ws_name=ws_name)
        self.assertEqual(rc, 0, err)
        self.assertNotIn("Traceback", err)
        return probe, engine_passwords, out

if __name__ == "__main__":
    unittest.main()
