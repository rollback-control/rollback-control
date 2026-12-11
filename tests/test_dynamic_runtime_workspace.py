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
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from rollback_control.cli import _normalize_user_path_input
from rollback_control.cli import main as cli_main
from rollback_control.runtime_config import get_workspace_state_candidates


class TestDynamicRuntimeWorkspace(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = os.getcwd()
        self.tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self.tmp.name).resolve()
        self.default_cwd = self.tmp_path / "default_cwd"
        self.default_cwd.mkdir()
        os.chdir(self.default_cwd)
        self.state_file = self.tmp_path / ".active_workspace_state.json"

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


if __name__ == "__main__":
    unittest.main()
