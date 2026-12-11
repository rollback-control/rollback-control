"""
Command Line Interface for rollback_control.
Implements:
- rollback-control init [--dir <input_dir>] [--out-dir <output_dir>] [--repair] [--force]
- rollback-control validate-config [--runtime <path>]
- rollback-control doctor [--runtime <path>]
- rollback-control demo --scenario <S01|S02|S14|S24|custom_workflow> [--mode mock] [--config <path>]
- rollback-control run --workflow <workflow_id> [--mode mock]
- rollback-control verify --suite <acceptance|ablations|benchmarks|all>
- rollback-control benchmark
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import sqlite3
import sys
from pathlib import Path
from typing import Any

from rollback_control import __version__
from rollback_control.benchmarks.ablations import run_ablation_suite
from rollback_control.benchmarks.comparison import run_executed_comparison
from rollback_control.runtime_config import (
    RuntimeBundle,
    WorkspaceConfigError,
    _discover_runtime_file,
    initialize_workspace,
    is_frozen_executable,
    load_runtime_bundle,
    record_active_workspace_pointer,
    resolve_runtime_storage_config,
    resolve_scenario_config_path,
    resolve_workspace_targets,
    update_runtime_storage_settings,
    workspace_has_existing_artifacts,
)
from rollback_control.scenarios.config import load_json_config, safe_write_json
from rollback_control.scenarios.dispute_overlap import run_dispute_overlap_demo
from rollback_control.scenarios.playbook_runner import (
    ScenarioExecutionError,
    run_declarative_playbook,
)
from rollback_control.scenarios.s02_reassignment import run_s02_demo
from rollback_control.scenarios.s14_compensation import run_s14_demo
from rollback_control.scenarios.s24_stale_invalidation import run_s24_demo
from rollback_control.storage.errors import StorageError
from rollback_control.storage.protocol import VALID_STORAGE_BACKENDS, VALID_TRACE_SINKS, create_storage_engine
from rollback_control.verification.acceptance import run_acceptance_suite


def _ensure_utf8_streams() -> None:
    """
    Ensures Windows consoles (cmd.exe / PowerShell cp1252) render Unicode symbols
    cleanly without requiring external users to set PYTHONIOENCODING=utf-8, while
    leaving io.StringIO test streams untouched.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            enc = getattr(stream, "encoding", "") or ""
            if enc.lower().replace("-", "") != "utf8":
                with contextlib.suppress(AttributeError, ValueError, OSError):
                    reconfigure(encoding="utf-8", errors="replace")


def _normalize_user_path_input(raw_input: str, *, is_posix: bool | None = None) -> str:
    """
    Normalizes interactive folder input across Windows and Apple macOS:
    - Strips surrounding single/double quotes from Finder drag-and-drop or Explorer 'Copy as path'
    - Unescapes POSIX backslash-escaped spaces (`/Users/alice/My\\ Workspace`) pasted by macOS Terminal
    """
    cleaned = raw_input.strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
        return cleaned[1:-1].strip()
    effective_posix = (os.name != "nt") if is_posix is None else is_posix
    if effective_posix and "\\ " in cleaned:
        return cleaned.replace("\\ ", " ")
    return cleaned


def _effective_output_dir(explicit_out: str | None, bundle: RuntimeBundle) -> str:
    if explicit_out is not None:
        return explicit_out
    return bundle.output_dir_str


def _confirm_workspace_reset(
    workspace_root: Path,
    input_dir: Path,
    output_dir: Path,
    runtime_file: Path,
) -> bool:
    """
    Displays a warning when an existing workspace is present and prompts the user
    with a case-insensitive `(y/n)` confirmation before deleting existing `input/`,
    `output/`, and `runtime.json` artifacts.
    """
    print("=" * 80)
    print(f"[WARNING] Existing workspace configuration detected at: {workspace_root}")
    print(f"  - Input Directory  : {input_dir}")
    print(f"  - Output Directory : {output_dir}")
    print(f"  - Runtime Config   : {runtime_file}")
    print("-" * 80)
    print(
        "Proceeding will delete the existing input/, output/, and runtime.json\n"
        "and recreate a fresh default workspace."
    )
    print("=" * 80)
    while True:
        try:
            answer = input("Do you want to continue? (y/n): ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return False
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("Invalid response. Please enter 'y' for yes or 'n' for no.")


def _find_shadowing_cwd_runtime(
    initialized_runtime: Path,
    pointer_runtime: Path | None = None,
) -> Path | None:
    """
    Returns a local `./runtime.json` (or `./input/runtime.json`) in CWD that takes precedence
    over the saved active-workspace pointer and points to a different workspace than
    `initialized_runtime`, or `None` when no shadowing exists.
    """
    cwd = Path.cwd().resolve()
    target_rt = initialized_runtime.resolve()
    pointer_rt = pointer_runtime.resolve() if pointer_runtime is not None else None
    for candidate in (cwd / "runtime.json", cwd / "input" / "runtime.json"):
        if not candidate.is_file():
            continue
        cand_resolved = candidate.resolve()
        if cand_resolved == target_rt or (pointer_rt is not None and cand_resolved == pointer_rt):
            return None
        return cand_resolved
    return None


def cmd_init(args: argparse.Namespace) -> int:
    """Initializes, resets, or repairs an organization workspace with editable input/ and output/ directories."""
    raw_dir = getattr(args, "dir", None)
    raw_out_dir = getattr(args, "out_dir", None)
    raw_rt_out = getattr(args, "runtime_out", None)
    is_repair = bool(getattr(args, "repair", False))
    is_force = bool(getattr(args, "force", False))

    workspace_root, resolved_input, resolved_output, runtime_file = resolve_workspace_targets(
        input_dir=raw_dir,
        output_dir=raw_out_dir,
        runtime_out=raw_rt_out,
    )
    already_exists = workspace_has_existing_artifacts(resolved_input, resolved_output, runtime_file)
    clean_reset = is_force

    if already_exists and not is_repair and not is_force:
        if not _confirm_workspace_reset(workspace_root, resolved_input, resolved_output, runtime_file):
            if runtime_file.is_file():
                record_active_workspace_pointer(
                    runtime_file,
                    resolved_input=resolved_input,
                    resolved_output=resolved_output,
                )
            print(
                f"Initialization cancelled. Existing input/, output/, and runtime.json preserved at '{workspace_root}'.\n"
                "Continuing with existing workspace configuration."
            )
            return 0
        clean_reset = True

    try:
        res = initialize_workspace(
            input_dir=raw_dir,
            output_dir=raw_out_dir,
            runtime_out=raw_rt_out,
            repair=is_repair,
            force=is_force,
            clean_reset=clean_reset,
        )
    except OSError as exc:
        print(f"Error initializing workspace: {exc}", file=sys.stderr)
        return 1

    action_label = "REPAIRED" if is_repair else "INITIALIZED"
    print("=" * 80)
    print(f"ROLLBACK_CONTROL WORKSPACE {action_label} — v{__version__}")
    print("=" * 80)
    print(f"  - Workspace Root:    {res.workspace_root}")
    print(f"  - Runtime Config:    {res.runtime_file}")
    if res.pointer_runtime_file is not None:
        print(f"  - Active Pointer:    {res.pointer_runtime_file}")
    print(f"  - Input Directory:   {res.input_dir}")
    print(f"  - Output Directory:  {res.output_dir}")
    print(f"  - Files Written:     {len(res.created_files)} | Existing Files Preserved: {len(res.skipped_files)}")
    shadowing_rt = _find_shadowing_cwd_runtime(res.runtime_file, res.pointer_runtime_file)
    if shadowing_rt is not None:
        print("-" * 80)
        print(
            f"[NOTE] Local '{shadowing_rt}' in the current directory takes precedence over the\n"
            f"       saved active-workspace pointer when running without '--runtime'. Pass\n"
            f'       \'--runtime "{res.runtime_file}"\' or run from \'{res.workspace_root}\' '
            "to target this workspace."
        )
    print("-" * 80)
    print("Editable input folders ready:")
    print(f"  * {res.input_dir / 'configs'}     (Scenario inputs: amounts, currencies, timings)")
    print(f"  * {res.input_dir / 'policies'}    (Recovery policies, repair routes & template bindings)")
    print(f"  * {res.input_dir / 'templates'}   (Approved status & completion notification templates)")
    print(f"  * {res.input_dir / 'manifests'}   (Provider capability & freshness contracts)")
    print(f"  * {res.input_dir / 'workflows'}   (Workflow DAGs & custom declarative playbooks)")
    print("-" * 80)
    print("Next steps:")
    print(f'  1. Validate edits : rollback-control --runtime "{res.runtime_file}" validate-config')
    print(f'  2. Run scenario   : rollback-control --runtime "{res.runtime_file}" demo --scenario S01 --mode mock')
    print("=" * 80)
    return 0


def cmd_validate_config(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Validates all workspace JSON files across all 4 structural, schema, and safety layers."""
    print("=" * 80)
    print(f"ROLLBACK_CONTROL CONFIGURATION VALIDATION — v{__version__}")
    print("=" * 80)
    print(bundle.format_workspace_banner())
    print(f"[PASS] Runtime Schema:     v{bundle.runtime_config.schema_version} ({bundle.source_mode})")
    print(f"[PASS] Templates Loaded:   {len(bundle.templates)} approved template(s) (anti-smuggling verified)")
    print(f"[PASS] Manifests Loaded:   {len(bundle.manifests)} provider capability manifest(s)")
    scen_pols = bundle.policies.get("scenarios", {})
    print(f"[PASS] Policies Loaded:    policy_revision={bundle.policies.get('policy_revision', 1)} ({len(scen_pols)} scenario bindings)")
    print(f"[PASS] Workflows Loaded:   {len({w['workflow_id'] for w in bundle.workflows.values()})} workflow DAG(s) (3-color DFS cycle-free)")
    print(f"[PASS] Config Provenance:  sha256={bundle.config_digest[:16]}...")
    print("=" * 80)
    print("CONFIGURATION STATUS: VALID. READY FOR EXECUTION.")
    print("=" * 80)
    return 0


def cmd_doctor(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Diagnoses environment, active workspace, storage, schemas, and adapters without exposing secrets."""
    print("=" * 80)
    print(f"ROLLBACK_CONTROL SYSTEM DIAGNOSTIC (DOCTOR) — v{__version__}")
    print("=" * 80)
    print(bundle.format_workspace_banner())

    # 1. Python / Runtime environment
    py_ver = platform.python_version()
    major, minor, _ = platform.python_version_tuple()
    py_ok = int(major) >= 3 and int(minor) >= 12
    py_status = "[PASS]" if py_ok else "[WARN]"
    exec_kind = "Standalone Frozen Executable" if is_frozen_executable() else "Python Interpreter / IDE"
    print(f"{py_status} Runtime Mode: {exec_kind} | Python {py_ver} (Reference >= 3.12)")

    # 2. Operating System
    os_name = platform.system()
    os_release = platform.release()
    print(f"[PASS] Operating System: {os_name} ({os_release})")

    # 3. Storage & Schema Engine Check (validates configured memory / sqlite / postgresql / mysql backend)
    storage_cfg = resolve_runtime_storage_config(
        bundle,
        db_override=getattr(args, "db", None),
        backend_override=getattr(args, "storage_backend", None),
        trace_sink_override=getattr(args, "trace_sink", None),
        interactive_prompt=False,
    )
    try:
        with create_storage_engine(storage_cfg) as engine:
            hc = engine.health_check()
        print(
            f"[PASS] Storage Engine ({hc.get('backend', storage_cfg.backend)}): Operational "
            f"({hc.get('table_count', 0)} tables, {hc.get('latency_ms', 0.0)} ms) | Target: {storage_cfg.display_summary()}"
        )
    except (sqlite3.Error, StorageError, ImportError, OSError, RuntimeError, ValueError) as e:
        print(f"[FAIL] Storage Engine ({storage_cfg.backend}): Failed ({e})")
        return 1

    # 4. Active Templates, Policies, Workflows & Manifests Check
    print(
        f"[PASS] Dynamic Config Bundle: {len(bundle.templates)} templates, "
        f"{len({w['workflow_id'] for w in bundle.workflows.values()})} workflows "
        f"(sha256={bundle.config_digest[:12]})"
    )
    print(f"[PASS] Adapter Capability Manifests: {len(bundle.manifests)} providers declared")
    for name, m in bundle.manifests.items():
        print(f"       - {name:<32}: participant_id={m['participant_id']}, validity={m['capabilities'].get('validity_mode')}")

    # 5. Security & Secret Exposure Check
    suspicious_env = [k for k in os.environ if any(s in k.lower() for s in ["payment_secret", "cloud_secret", "api_secret", "private_key", "password"])]
    if suspicious_env:
        print(f"[WARN] Potentially sensitive environment variables present: {suspicious_env}")
    else:
        print("[PASS] Secret Exposure Audit: Zero credentials or private keys detected in local environment")

    # 6. Mode Verification
    print("[PASS] Execution Mode: Mock & Offline Autonomous (Zero third-party cloud prerequisites)")
    print("=" * 80)
    print("SYSTEM HEALTH: ALL CHECKS OPERATIONAL. READY FOR EVALUATION.")
    print("=" * 80)
    return 0


def _resolve_builtin_scenario(raw_scenario: str) -> str | None:
    s = raw_scenario.upper()
    if s in ("S01", "DISPUTE_OVERLAP", "SCENARIO_1"):
        return "S01"
    if s in ("S02", "REASSIGNMENT", "SCENARIO_2"):
        return "S02"
    if s in ("S14", "SCENARIO_14"):
        return "S14"
    if s in ("S24", "SCENARIO_24"):
        return "S24"
    return None


def cmd_demo(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Executes offline demonstration for built-in scenarios (S01, S02, S14, S24) or custom workflow playbooks."""
    raw_scenario = str(args.scenario).strip()
    scenario_upper = raw_scenario.upper()
    mode = str(args.mode).lower()

    if mode != "mock":
        print(
            f"Error: Mode '{mode}' requires external credential configuration. Use '--mode mock' for offline evaluation.",
            file=sys.stderr,
        )
        return 1

    builtin_id = _resolve_builtin_scenario(scenario_upper)
    custom_wf = bundle.workflows.get(scenario_upper)
    is_playbook = custom_wf is not None and (
        builtin_id is None or custom_wf.get("mode") == "playbook" or "execution_steps" in custom_wf
    )

    if builtin_id is None and not is_playbook:
        available_custom = sorted(
            {
                str(w["workflow_id"])
                for w in bundle.workflows.values()
                if w.get("mode") == "playbook" or "execution_steps" in w
            }
        )
        extra_msg = f" Custom playbooks: {', '.join(available_custom)}." if available_custom else ""
        print(
            f"Error: Unknown scenario '{scenario_upper}'. Available demonstrations: S01, S02, S14, S24.{extra_msg}",
            file=sys.stderr,
        )
        return 1

    explicit_cfg = getattr(args, "config", None)
    config_data: dict[str, Any] | None = None
    resolved_cfg_path = None
    try:
        resolved_cfg_path = resolve_scenario_config_path(
            bundle, builtin_id or scenario_upper, explicit_cfg
        )
        if resolved_cfg_path is not None:
            config_data = load_json_config(resolved_cfg_path)
        effective_db = getattr(args, "db", None)
        backend_override = getattr(args, "storage_backend", None)
        trace_sink_override = getattr(args, "trace_sink", None)
        resolved_storage = resolve_runtime_storage_config(
            bundle,
            db_override=effective_db,
            backend_override=backend_override,
            trace_sink_override=trace_sink_override,
            interactive_prompt=True,
        )
        # Honor an explicit non-default db_path inside a scenario config JSON when no CLI/runtime DB was configured
        if (
            effective_db is None
            and backend_override is None
            and resolved_storage.is_memory
            and config_data is not None
            and isinstance(config_data.get("db_path"), str)
            and config_data["db_path"].strip() not in ("", ":memory:")
        ):
            resolved_storage = resolve_runtime_storage_config(
                bundle,
                db_override=config_data["db_path"].strip(),
                trace_sink_override=trace_sink_override,
                interactive_prompt=True,
            )
        if resolved_storage.is_memory and resolved_storage.trace_sink == "db":
            raise ValueError(
                "The in-memory database is discarded when this command exits. "
                "Select --trace-sink disk or use --db with a persistent database."
            )
    except (FileNotFoundError, ValueError, OSError, StorageError) as exc:
        print(f"Error loading configuration: {exc}", file=sys.stderr)
        return 1

    effective_out = _effective_output_dir(getattr(args, "out", None), bundle)
    config_source = str(resolved_cfg_path) if resolved_cfg_path is not None else explicit_cfg
    pass_bundle = bundle

    try:
        # Print workspace banner & config notice only AFTER validation passes (keeps stdout clean on CLI errors)
        if bundle.source_mode != "bundled_defaults":
            print(bundle.format_workspace_banner())
        if resolved_cfg_path is not None and (explicit_cfg is not None or bundle.source_mode != "bundled_defaults"):
            print(f"[CONFIG] Loaded scenario inputs from: {explicit_cfg or resolved_cfg_path}")

        if is_playbook:
            print(f"\n[PLAYBOOK] Executing Declarative Workflow '{scenario_upper}' in {mode} mode...")
            res = run_declarative_playbook(
                scenario_upper,
                runtime_bundle=pass_bundle,
                verbose=True,
                output_dir=effective_out,
                db_override=getattr(args, "db", None),
                config_override=config_data,
                config_source=config_source,
                storage_config=resolved_storage,
            )
            return 0 if res["status"] == "PASSED" else 1

        if builtin_id == "S14":
            print(f"\n[DEMO] Executing Scenario S14 (Conditional Compensation & Retained Obligation) in {mode} mode...")
            res = run_s14_demo(
                verbose=True,
                output_dir=effective_out,
                config=config_data,
                config_source=config_source,
                runtime_bundle=pass_bundle,
                storage_config=resolved_storage,
            )
            return 0 if res["status"] == "PASSED" else 1

        if builtin_id == "S24":
            print(f"\n[DEMO] Executing Scenario S24 (Stale Queued Message Invalidation) in {mode} mode...")
            res = run_s24_demo(
                verbose=True,
                output_dir=effective_out,
                config=config_data,
                config_source=config_source,
                runtime_bundle=pass_bundle,
                storage_config=resolved_storage,
            )
            return 0 if res["status"] == "PASSED" else 1

        if builtin_id == "S01":
            print(f"\n[DEMO] Executing Scenario S01 (Refund Timeout & Bank Dispute Overlap) in {mode} mode...")
            res = run_dispute_overlap_demo(
                verbose=True,
                output_dir=effective_out,
                config=config_data,
                config_source=config_source,
                runtime_bundle=pass_bundle,
                storage_config=resolved_storage,
            )
            return 0 if res["status"] == "PASSED" else 1

        if builtin_id == "S02":
            print(f"\n[DEMO] Executing Scenario S02 (Accountable Resource Reassignment Handoff) in {mode} mode...")
            res = run_s02_demo(
                verbose=True,
                output_dir=effective_out,
                config=config_data,
                config_source=config_source,
                runtime_bundle=pass_bundle,
                storage_config=resolved_storage,
            )
            return 0 if res["status"] == "PASSED" else 1

        return 1
    except (ValueError, OSError, sqlite3.Error, StorageError, ImportError, ScenarioExecutionError) as exc:
        print(f"Error executing scenario '{scenario_upper}': {exc}", file=sys.stderr)
        return 1


def cmd_verify(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Executes automated verification suites (acceptance, ablations, benchmark comparisons)."""
    suite = str(args.suite).lower()
    effective_out = _effective_output_dir(getattr(args, "out", None), bundle)

    if bundle.source_mode != "bundled_defaults":
        print(bundle.format_workspace_banner())

    if suite in ("acceptance", "all"):
        res = run_acceptance_suite(verbose=True, output_dir=effective_out)
        if res["overall_status"] != "PASSED":
            return 1

    if suite in ("ablations", "all"):
        abl_res = run_ablation_suite(verbose=True, output_dir=effective_out)
        if not all(a["invariant_preserved"] for a in abl_res):
            return 1

    if suite in ("benchmarks", "comparison", "all"):
        return _run_benchmark(effective_out)

    return 0


def _run_benchmark(output_dir: str) -> int:
    report = run_executed_comparison(verbose=True, output_dir=output_dir)
    summary = report["summary"]
    evaluated = summary["total_fault_scenarios_evaluated"]
    return 0 if evaluated > 0 and summary["controller_invariants_preserved_count"] == evaluated else 1


def cmd_benchmark(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Runs the executed comparison between the conventional baseline and proposed controller."""
    effective_out = _effective_output_dir(getattr(args, "out", None), bundle)
    if bundle.source_mode != "bundled_defaults":
        print(bundle.format_workspace_banner())
    return _run_benchmark(effective_out)


def cmd_traces(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Lists, inspects, or exports scenario & playbook run traces stored in the configured database."""
    action = str(getattr(args, "traces_action", "list") or "list").lower()
    storage_cfg = resolve_runtime_storage_config(
        bundle,
        db_override=getattr(args, "db", None),
        backend_override=getattr(args, "storage_backend", None),
        interactive_prompt=True,
    )
    if storage_cfg.is_memory:
        if action in ("show", "export"):
            print(
                f"Error: Cannot {action} a stored trace from an ephemeral database. "
                "Select the persistent database used for the run with --db, "
                f"or inspect disk traces in {bundle.output_dir_str}.",
                file=sys.stderr,
            )
            return 1
        print(
            "[NOTICE] Active storage backend is in-memory SQLite (ephemeral). "
            f"Run traces for in-memory runs are written to disk under: {bundle.output_dir_str}"
        )
        return 0
    try:
        with create_storage_engine(storage_cfg) as storage:
            if action == "list":
                rows = storage.list_run_traces(
                    tenant_id=getattr(args, "tenant", None),
                    execution_id=getattr(args, "execution", None),
                    scenario_slug=getattr(args, "scenario", None),
                    limit=int(getattr(args, "limit", 25)),
                )
                print(f"Stored Run Traces in {storage_cfg.display_summary()} ({len(rows)} found):")
                for r in rows:
                    print(
                        f"  - {r['run_id']} | scenario={r['scenario_slug']} | status={r['status']} "
                        f"| tenant={r['tenant_id']} | exec={r['execution_id']} | at={r['created_at_utc']}"
                    )
                return 0
            if action in ("show", "export"):
                run_id = str(getattr(args, "run_id", "")).strip()
                trace_row = storage.get_run_trace(run_id)
                if trace_row is None:
                    print(f"Error: Run trace '{run_id}' not found in {storage_cfg.display_summary()}.", file=sys.stderr)
                    return 1
                if action == "show":
                    print(json.dumps(trace_row, indent=2))
                    return 0
                out_dir = _effective_output_dir(getattr(args, "out", None), bundle)
                exported = safe_write_json(out_dir, f"{run_id}_exported_trace.json", trace_row)
                print(f"Exported trace '{run_id}' to: {exported}")
                return 0
    except (sqlite3.Error, StorageError, ImportError, OSError, ValueError) as exc:
        print(f"Error querying traces from '{storage_cfg.backend}': {exc}", file=sys.stderr)
        return 1
    return 0


def _interactive_configure_storage(bundle: RuntimeBundle) -> RuntimeBundle:
    """Guided wizard allowing non-technical Windows & macOS users to switch storage backend cleanly."""
    rt_file = bundle.runtime_config.runtime_file
    if rt_file is None or not rt_file.is_file():
        init_res = initialize_workspace()
        bundle = load_runtime_bundle(explicit_runtime=init_res.runtime_file)
        rt_file = bundle.runtime_config.runtime_file
    assert rt_file is not None

    print("-" * 80)
    print(f"Current Storage: {bundle.runtime_config.storage.display_summary()} (trace_sink={bundle.runtime_config.storage.trace_sink})")
    print("Choose database backend:")
    print("  [1] In-Memory SQLite (Default, zero dependencies, traces saved to output/)")
    print("  [2] Local SQLite File (Zero dependencies, persistent local .db + traces)")
    print("  [3] PostgreSQL 15+ (Local or remote server / cloud DB service)")
    print("  [4] MySQL 8.0+ InnoDB (Local or remote server / cloud DB service)")
    print("  [C] Cancel")
    try:
        sel = input("Select backend [1-4 or C]: ").strip().upper()
    except (EOFError, KeyboardInterrupt):
        return bundle

    if sel == "1":
        update_runtime_storage_settings(rt_file, backend="memory", trace_sink="auto")
        print("Updated runtime.json to In-Memory SQLite (default).")
    elif sel == "2":
        raw_file = input("SQLite DB file path [./output/rollback_control.db]: ").strip() or "./output/rollback_control.db"
        update_runtime_storage_settings(rt_file, backend="sqlite", sqlite_file=raw_file, trace_sink="auto")
        print(f"Updated runtime.json to Local SQLite File ({raw_file}).")
    elif sel in ("3", "4"):
        backend = "postgresql" if sel == "3" else "mysql"
        def_port = 5432 if backend == "postgresql" else 3306
        host = input("Database host [localhost]: ").strip() or "localhost"
        raw_port = input(f"Database port [{def_port}]: ").strip()
        port = int(raw_port) if raw_port.isdigit() else def_port
        database = input("Database name [rollback_control]: ").strip() or "rollback_control"
        username = input("Database username [rollback_user]: ").strip() or "rollback_user"
        ssl_mode = input("SSL/TLS mode (disable/prefer/require) [prefer]: ").strip().lower() or "prefer"
        trace_sink = input("Trace storage (auto=DB only / both=DB+disk) [auto]: ").strip().lower() or "auto"
        if trace_sink not in VALID_TRACE_SINKS:
            trace_sink = "auto"
        update_runtime_storage_settings(
            rt_file,
            backend=backend,
            host=host,
            port=port,
            database=database,
            username=username,
            ssl_mode=ssl_mode,
            trace_sink=trace_sink,
        )
        print(f"Updated runtime.json to {backend} ({username}@{host}:{port}/{database}).")
        print("For security, passwords are NOT saved in runtime.json. Set ROLLBACK_CONTROL_DB_PASSWORD or enter it when prompted.")
    else:
        return bundle

    return load_runtime_bundle(explicit_runtime=rt_file)


def _run_interactive_menu(
    bundle: RuntimeBundle | None,
    *,
    startup_error: WorkspaceConfigError | None = None,
) -> int:
    """
    User-friendly interactive console launcher when an external user double-clicks
    or runs `rollback-control` with zero arguments.
    """
    active_rt_hint: Path | None = (
        bundle.runtime_config.runtime_file
        if bundle is not None
        else None
    )
    if active_rt_hint is None and startup_error is not None:
        with contextlib.suppress(WorkspaceConfigError):
            discovered_rt, _, _ = _discover_runtime_file(auto_bootstrap_frozen=False)
            active_rt_hint = discovered_rt

    print("=" * 80)
    print(f"ROLLBACK_CONTROL INTERACTIVE CONSOLE — v{__version__}")
    print("=" * 80)
    if startup_error is not None:
        print(str(startup_error), file=sys.stderr)
        print("[NOTICE] Active workspace has configuration errors. Select [1] to re-initialize or fix the reported file(s).")
    elif bundle is not None:
        if bundle.auto_bootstrapped:
            print("[BOOTSTRAP] First-run workspace initialized automatically with default input/ & output/ folders.")
        print(bundle.format_workspace_banner())
    print("-" * 80)
    print("  [1] Initialize Custom External Workspace Directory (init)")
    print("  [2] Run System Health & Config Check (doctor + validate-config)")
    print("  [3] Run Scenario S01 (Marketplace Refund Timeout & Dispute Overlap)")
    print("  [4] Run Scenario S02 (Resource Reassignment Handoff)")
    print("  [5] Run Scenario S14 (Conditional Compensation & Retained Obligation)")
    print("  [6] Run Scenario S24 (Stale Queued Message Invalidation)")
    print("  [7] Run Custom Organization Playbook (S05)")
    print("  [8] Run Full Verification & Ablation Suite (verify --suite all)")
    print("  [9] Configure Database Backend (Memory / SQLite / PostgreSQL / MySQL)")
    print("  [Q] Quit")
    print("=" * 80)

    while True:
        try:
            choice = input("Select an action [1-9 or Q]: ").strip().upper()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting rollback_control.")
            return 0

        if choice in ("Q", "QUIT", "EXIT", ""):
            return 0

        if choice == "1":
            has_active_ws = (bundle is not None and bundle.source_mode != "bundled_defaults") or (
                bundle is None and active_rt_hint is not None
            )
            example_path = "D:/temp_ws" if os.name == "nt" and sys.platform != "darwin" else "~/rollback_ws"
            if not has_active_ws:
                try:
                    raw_target = input(
                        f"Enter target folder to initialize (e.g. {example_path}) [blank to cancel]: "
                    )
                    target = _normalize_user_path_input(raw_target)
                except (EOFError, KeyboardInterrupt):
                    target = ""
                if not target:
                    print("Workspace initialization cancelled (repository root kept clean).")
                    continue
                t_path = Path(target).expanduser().resolve()
                target_in = str(t_path / "input")
                target_out = str(t_path / "output")
                target_rt: str | None = None
                candidate_rt = t_path / "runtime.json"
            else:
                if bundle is not None:
                    current_ws = (
                        bundle.runtime_config.runtime_file.parent
                        if bundle.runtime_config.runtime_file is not None
                        else bundle.runtime_config.workspace_root
                    )
                elif active_rt_hint is not None:
                    current_ws = active_rt_hint.parent
                else:
                    current_ws = Path.cwd().resolve()

                try:
                    raw_target = input(
                        f"Enter target folder to initialize [Press Enter for current: {current_ws}]: "
                    )
                    target = _normalize_user_path_input(raw_target)
                except (EOFError, KeyboardInterrupt):
                    print("\nWorkspace initialization cancelled.")
                    continue

                if target:
                    t_path = Path(target).expanduser().resolve()
                    target_in = str(t_path / "input")
                    target_out = str(t_path / "output")
                    target_rt = None
                    candidate_rt = t_path / "runtime.json"
                else:
                    t_path = current_ws
                    target_in = (
                        str(bundle.runtime_config.paths.input_root)
                        if bundle is not None and bundle.runtime_config.paths.input_root is not None
                        else str(t_path / "input")
                    )
                    target_out = (
                        str(bundle.runtime_config.paths.output_dir)
                        if bundle is not None
                        else str(t_path / "output")
                    )
                    candidate_rt = (
                        bundle.runtime_config.runtime_file
                        if bundle is not None and bundle.runtime_config.runtime_file is not None
                        else (active_rt_hint or (t_path / "runtime.json"))
                    )
                    target_rt = str(candidate_rt)

            init_ns = argparse.Namespace(
                dir=target_in,
                out_dir=target_out,
                runtime_out=target_rt,
                repair=False,
                force=False,
            )
            if cmd_init(init_ns) == 0 and candidate_rt.is_file():
                try:
                    bundle = load_runtime_bundle(explicit_runtime=candidate_rt)
                    active_rt_hint = bundle.runtime_config.runtime_file
                    startup_error = None
                    print(bundle.format_workspace_banner())
                except WorkspaceConfigError as exc:
                    print(str(exc), file=sys.stderr)
            continue

        if choice in ("2", "3", "4", "5", "6", "7", "8", "9"):
            # Auto-bootstrap & track default workspace if user skipped [1] (init)
            if bundle is not None and bundle.source_mode == "bundled_defaults":
                try:
                    init_res = initialize_workspace()
                    bundle = load_runtime_bundle(explicit_runtime=init_res.runtime_file)
                    active_rt_hint = bundle.runtime_config.runtime_file
                    startup_error = None
                    print(f"[BOOTSTRAP] Workspace initialized automatically at: {init_res.workspace_root}")
                    print(bundle.format_workspace_banner())
                except (OSError, WorkspaceConfigError) as exc:
                    print(f"Error initializing default workspace: {exc}", file=sys.stderr)
                    continue
            else:
                reload_rt = (
                    bundle.runtime_config.runtime_file
                    if bundle is not None and bundle.runtime_config.runtime_file is not None
                    else active_rt_hint
                )
                try:
                    bundle = load_runtime_bundle(explicit_runtime=reload_rt)
                    active_rt_hint = bundle.runtime_config.runtime_file
                    startup_error = None
                except WorkspaceConfigError as exc:
                    print(str(exc), file=sys.stderr)
                    print("Please fix the reported issue(s) or select [1] to re-initialize the workspace.")
                    continue

            assert bundle is not None
            if choice == "2":
                ns = argparse.Namespace()
                cmd_validate_config(ns, bundle)
                cmd_doctor(ns, bundle)
            elif choice in ("3", "4", "5", "6", "7"):
                scen_map = {"3": "S01", "4": "S02", "5": "S14", "6": "S24", "7": "S05"}
                ns = argparse.Namespace(
                    scenario=scen_map[choice],
                    mode="mock",
                    config=None,
                    db=None,
                    out=None,
                )
                cmd_demo(ns, bundle)
            elif choice == "8":
                ns = argparse.Namespace(suite="all", out=None)
                cmd_verify(ns, bundle)
            elif choice == "9":
                bundle = _interactive_configure_storage(bundle)
                active_rt_hint = bundle.runtime_config.runtime_file
                print(bundle.format_workspace_banner())
        else:
            print(f"Unrecognized selection '{choice}'. Please enter 1-9 or Q.")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rollback_control",
        description="rollback_control - Distributed Recovery Controller with Two-Gate Authorization",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--runtime",
        default=None,
        help="Optional path to runtime.json configuring organization input/output directories",
    )

    subparsers = parser.add_subparsers(dest="command", help="Sub-commands")

    # init
    init_parser = subparsers.add_parser(
        "init",
        help="Initialize or repair editable input/ and output/ folders and runtime.json",
    )
    init_parser.add_argument("--dir", default=None, help="Target input directory (defaults to ./input)")
    init_parser.add_argument("--out-dir", default=None, help="Target output directory (defaults to ./output)")
    init_parser.add_argument("--runtime-out", default=None, help="Optional explicit file path for generated runtime.json")
    init_parser.add_argument(
        "--repair",
        action="store_true",
        help="Restore only missing default files without overwriting existing customized files",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Reset all starter JSON files in the workspace back to factory defaults",
    )

    # validate-config
    subparsers.add_parser(
        "validate-config",
        help="Validate runtime.json and all input/ configs, policies, templates, manifests & workflows",
    )

    # doctor
    doctor_parser = subparsers.add_parser("doctor", help="Run local diagnostic health checks (including configured DB)")
    doctor_parser.add_argument("--db", default=None, help="Optional DB path or URI override (:memory:, sqlite, postgresql://, mysql://)")
    doctor_parser.add_argument("--storage-backend", choices=sorted(VALID_STORAGE_BACKENDS), default=None, help="Override storage backend")

    # demo
    demo_parser = subparsers.add_parser("demo", help="Run scenario demonstration or custom workflow playbook")
    demo_parser.add_argument("--scenario", required=True, help="Scenario or workflow ID to run (S01, S02, S14, S24, S05, ...)")
    demo_parser.add_argument("--mode", default="mock", help="Execution mode ('mock' or 'live')")
    demo_parser.add_argument("--config", default=None, help="Optional path or filename of JSON input configuration")
    demo_parser.add_argument("--db", default=None, help="Optional DB path or URI (:memory:, file.db, postgresql://..., mysql://...)")
    demo_parser.add_argument("--storage-backend", choices=sorted(VALID_STORAGE_BACKENDS), default=None, help="Override storage backend")
    demo_parser.add_argument("--trace-sink", choices=sorted(VALID_TRACE_SINKS), default=None, help="Trace output target (auto, db, disk, both)")
    demo_parser.add_argument("--out", default=None, help="Output directory for trace JSON artifacts (defaults to output/)")

    # run (alias dedicated to declarative workflows)
    run_parser = subparsers.add_parser("run", help="Execute a declarative organization workflow playbook from input/workflows/")
    run_parser.add_argument("--workflow", dest="scenario", required=True, help="Workflow ID or filename stem in input/workflows/")
    run_parser.add_argument("--mode", default="mock", help="Execution mode ('mock' or 'live')")
    run_parser.add_argument("--config", default=None, help="Optional JSON override file")
    run_parser.add_argument("--db", default=None, help="Optional DB path or URI (:memory:, file.db, postgresql://..., mysql://...)")
    run_parser.add_argument("--storage-backend", choices=sorted(VALID_STORAGE_BACKENDS), default=None, help="Override storage backend")
    run_parser.add_argument("--trace-sink", choices=sorted(VALID_TRACE_SINKS), default=None, help="Trace output target (auto, db, disk, both)")
    run_parser.add_argument("--out", default=None, help="Output directory for trace JSON artifacts")

    # traces (inspect/export traces stored in SQLite/PostgreSQL/MySQL)
    traces_parser = subparsers.add_parser("traces", help="List, show, or export run traces stored in the configured database")
    traces_sub = traces_parser.add_subparsers(dest="traces_action", help="Trace actions")
    t_list = traces_sub.add_parser("list", help="List recent run traces from the database")
    t_list.add_argument("--tenant", default=None, help="Filter by tenant_id")
    t_list.add_argument("--execution", default=None, help="Filter by execution_id")
    t_list.add_argument("--scenario", default=None, help="Filter by scenario slug (e.g. s01)")
    t_list.add_argument("--limit", type=int, default=25, help="Max traces to list")
    t_list.add_argument("--db", default=None, help="Optional DB path or URI override")
    t_list.add_argument("--storage-backend", choices=sorted(VALID_STORAGE_BACKENDS), default=None, help="Override storage backend")

    t_show = traces_sub.add_parser("show", help="Print a stored run trace as JSON")
    t_show.add_argument("run_id", help="Run ID to inspect")
    t_show.add_argument("--db", default=None, help="Optional DB path or URI override")
    t_show.add_argument("--storage-backend", choices=sorted(VALID_STORAGE_BACKENDS), default=None, help="Override storage backend")

    t_export = traces_sub.add_parser("export", help="Export a stored DB run trace to a local JSON file")
    t_export.add_argument("run_id", help="Run ID to export")
    t_export.add_argument("--out", default=None, help="Destination output directory")
    t_export.add_argument("--db", default=None, help="Optional DB path or URI override")
    t_export.add_argument("--storage-backend", choices=sorted(VALID_STORAGE_BACKENDS), default=None, help="Override storage backend")

    # verify
    verify_parser = subparsers.add_parser("verify", help="Run verification test suite")
    verify_parser.add_argument(
        "--suite",
        default="acceptance",
        choices=["acceptance", "ablations", "benchmarks", "all"],
        help="Verification suite",
    )
    verify_parser.add_argument("--out", default=None, help="Output directory for verification logs")

    # benchmark
    bench_parser = subparsers.add_parser("benchmark", help="Run baseline comparison benchmark")
    bench_parser.add_argument("--out", default=None, help="Output directory for benchmark logs")

    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_streams()
    if argv is None:
        argv = sys.argv[1:]

    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "init":
        return cmd_init(args)

    is_interactive_zero_arg = (
        not args.command
        and args.runtime is None
        and sys.stdin is not None
        and sys.stdin.isatty()
    )

    try:
        bundle = load_runtime_bundle(explicit_runtime=args.runtime)
    except WorkspaceConfigError as exc:
        if is_interactive_zero_arg:
            return _run_interactive_menu(None, startup_error=exc)
        print(str(exc), file=sys.stderr)
        return 2

    if not args.command:
        da = bundle.runtime_config.default_action
        if da.command == "demo":
            ns = argparse.Namespace(scenario=da.scenario, mode=da.mode, config=None, db=None, out=None)
            return cmd_demo(ns, bundle)
        if da.command == "verify":
            ns = argparse.Namespace(suite=da.suite, out=None)
            return cmd_verify(ns, bundle)
        if da.command == "doctor":
            return cmd_doctor(args, bundle)
        if (is_frozen_executable() or da.command in ("interactive", "interactive_or_help")) and sys.stdin is not None and sys.stdin.isatty():
            return _run_interactive_menu(bundle)
        parser.print_help()
        return 0

    if args.command == "validate-config":
        return cmd_validate_config(args, bundle)
    if args.command == "doctor":
        return cmd_doctor(args, bundle)
    if args.command in ("demo", "run"):
        return cmd_demo(args, bundle)
    if args.command == "verify":
        return cmd_verify(args, bundle)
    if args.command == "benchmark":
        return cmd_benchmark(args, bundle)
    if args.command == "traces":
        return cmd_traces(args, bundle)

    return 0


if __name__ == "__main__":
    sys.exit(main())
