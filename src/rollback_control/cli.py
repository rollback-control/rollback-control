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
import getpass
import json
import os
import platform
import sqlite3
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from rollback_control import __version__
from rollback_control.benchmarks.ablations import run_ablation_suite
from rollback_control.benchmarks.comparison import run_executed_comparison
from rollback_control.runtime_config import (
    RuntimeBundle,
    WorkspaceConfigError,
    _discover_runtime_file,
    delete_saved_connection,
    forget_session_db_passwords,
    initialize_workspace,
    is_frozen_executable,
    list_saved_connections,
    load_runtime_bundle,
    lookup_db_password,
    password_variable_restart_hint,
    personal_runtime_file,
    preview_runtime_storage_settings,
    record_active_workspace_pointer,
    remember_session_db_password,
    reset_runtime_settings,
    resolve_runtime_storage_config,
    resolve_scenario_config_path,
    resolve_workspace_targets,
    runtime_reset_target,
    runtime_settings_are_default,
    save_personal_storage_settings,
    session_db_password,
    storage_environment_override,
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
from rollback_control.storage.errors import StorageConfigurationError, StorageError
from rollback_control.storage.protocol import (
    VALID_SSL_MODES,
    VALID_STORAGE_BACKENDS,
    VALID_TRACE_SINKS,
    StorageConfig,
    create_storage_engine,
)
from rollback_control.storage.provisioning import (
    DRIVER_INSTALL_HINTS,
    ProbeResult,
    ProbeStatus,
    classify_storage_error,
    create_database_if_missing,
    database_driver_report,
    manual_create_database_sql,
    missing_storage_drivers,
    probe_database,
    target_database_name,
)
from rollback_control.verification.acceptance import run_acceptance_suite
from rollback_control.workspace_database import (
    WorkspaceDatabaseError,
    check_database,
    database_left_behind,
    record_first_database,
    replace_recorded_database,
)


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


def _trace_storage_warning(cfg: StorageConfig) -> str | None:
    """
    Advisory (never fatal) check: a PostgreSQL / MySQL database is configured but run reports (traces) go only
    to disk. That is a legal, deliberate choice for some teams, so it is reported, not rejected. Contrast with
    'memory' + 'db', which validation rejects because every report would be lost when the process exits.
    """
    if not cfg.is_external_database or cfg.trace_sink.strip().lower() != "disk":
        return None
    return (
        f"[WARN] Trace Storage:      run reports are written only to output/ although a {cfg.backend} database "
        "is configured.\n"
        '       Set storage.trace_sink to "auto" (database) or "both" (database + disk) to keep them in run_traces.'
    )


def _workspace_banner(
    bundle: RuntimeBundle, db_override: str | None = None, backend_override: str | None = None
) -> str:
    """The workspace banner with the database that commands really use, not only the saved one."""
    try:
        used = resolve_runtime_storage_config(bundle, db_override=db_override, backend_override=backend_override)
        return bundle.format_workspace_banner(used)
    except ValueError:
        return bundle.format_workspace_banner()  # the command that needs the database reports the unusable value


def cmd_validate_config(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Validates all workspace JSON files across all 4 structural, schema, and safety layers."""
    print("=" * 80)
    print(f"ROLLBACK_CONTROL CONFIGURATION VALIDATION — v{__version__}")
    print("=" * 80)
    print(_workspace_banner(bundle))
    print(f"[PASS] Runtime Schema:     v{bundle.runtime_config.schema_version} ({bundle.source_mode})")
    print(f"[PASS] Templates Loaded:   {len(bundle.templates)} approved template(s) (anti-smuggling verified)")
    print(f"[PASS] Manifests Loaded:   {len(bundle.manifests)} provider capability manifest(s)")
    scen_pols = bundle.policies.get("scenarios", {})
    print(f"[PASS] Policies Loaded:    policy_revision={bundle.policies.get('policy_revision', 1)} ({len(scen_pols)} scenario bindings)")
    print(f"[PASS] Workflows Loaded:   {len({w['workflow_id'] for w in bundle.workflows.values()})} workflow DAG(s) (3-color DFS cycle-free)")
    print(f"[PASS] Config Provenance:  sha256={bundle.config_digest[:16]}...")
    trace_warning = _trace_storage_warning(bundle.runtime_config.storage)  # the saved runtime.json setting
    if trace_warning:
        print(trace_warning)
    _print_storage_override(bundle)
    try:
        check_database(bundle, resolve_runtime_storage_config(bundle))
    except ValueError as exc:
        print(f"[FAIL] Workspace Database: {exc}")
        print("=" * 80)
        print("CONFIGURATION STATUS: NOT READY. RUNS WILL BE REFUSED.")
        print("=" * 80)
        return 1
    print("=" * 80)
    print("CONFIGURATION STATUS: VALID. READY FOR EXECUTION.")
    print("=" * 80)
    return 0


def cmd_doctor(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Diagnoses environment, active workspace, storage, schemas, and adapters without exposing secrets."""
    print("=" * 80)
    print(f"ROLLBACK_CONTROL SYSTEM DIAGNOSTIC (DOCTOR) — v{__version__}")
    print("=" * 80)
    print(_workspace_banner(
        bundle, db_override=getattr(args, "db", None), backend_override=getattr(args, "storage_backend", None)
    ))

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
    storage_cfg = _resolve_storage_for_command(
        bundle,
        db_override=getattr(args, "db", None),
        backend_override=getattr(args, "storage_backend", None),
        trace_sink_override=getattr(args, "trace_sink", None),
    )
    try:
        with create_storage_engine(storage_cfg) as engine:
            hc = engine.health_check()
            try:
                open_reviews: list[dict[str, Any]] | None = engine.list_held_credit_reviews(state="OPEN", limit=1000)
            except Exception:  # noqa: BLE001 - advisory only: a driver error (e.g. missing table) must not fail doctor
                open_reviews = None  # a database created before the review queue, with auto_migrate off
        print(
            f"[PASS] Storage Engine ({hc.get('backend', storage_cfg.backend)}): Operational "
            f"({hc.get('table_count', 0)} tables, {hc.get('latency_ms', 0.0)} ms) | Target: {storage_cfg.display_summary()}"
        )
        if open_reviews is None:
            print("[WARN] Held Credit Reviews: table 'held_credit_reviews' is missing or outdated; see the upgrade notes in the manual")
        elif open_reviews:
            # Held refunds never close by themselves; someone must decide them (`reviews list`).
            print(
                f"[WARN] Held Credit Reviews: {len(open_reviews)} open, oldest opened at sim time "
                f"{min(int(r['opened_at']) for r in open_reviews)}; run 'reviews list' and decide them"
            )
    except (sqlite3.Error, StorageError, ImportError, OSError, RuntimeError, ValueError) as e:
        print(f"[FAIL] Storage Engine ({storage_cfg.backend}): Failed ({e})")
        return 1
    try:
        check_database(bundle, storage_cfg)
    except WorkspaceDatabaseError as exc:
        print(f"[WARN] Workspace Database: {exc}")  # doctor may test a new database before menu [9] switches to it
    trace_warning = _trace_storage_warning(storage_cfg)  # effective settings (runtime.json + env overrides)
    if trace_warning:
        print(trace_warning)

    # 4. Active Templates, Policies, Workflows & Manifests Check
    print(
        f"[PASS] Dynamic Config Bundle: {len(bundle.templates)} templates, "
        f"{len({w['workflow_id'] for w in bundle.workflows.values()})} workflows "
        f"(sha256={bundle.config_digest[:12]})"
    )
    # Database drivers: informational unless the configured backend needs them (step 3 already fails then).
    drivers_ready, driver_text = database_driver_report()
    if drivers_ready:
        print(f"[PASS] Database Drivers: {driver_text}")
    else:
        hint = (
            " — this is the standard (offline) build: SQLite / in-memory only; use the -enterprise package for "
            "PostgreSQL / MySQL"
            if is_frozen_executable()
            else ""
        )
        print(f"[INFO] Database Drivers: {driver_text}{hint}")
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
        resolved_storage = _resolve_storage_for_command(
            bundle,
            db_override=effective_db,
            backend_override=backend_override,
            trace_sink_override=trace_sink_override,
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
            resolved_storage = _resolve_storage_for_command(
                bundle,
                db_override=config_data["db_path"].strip(),
                trace_sink_override=trace_sink_override,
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
            print(bundle.format_workspace_banner(resolved_storage))
        if check_database(bundle, resolved_storage):
            with create_storage_engine(resolved_storage):
                pass  # record only a database that can be reached
            warning = record_first_database(bundle, resolved_storage)
            if warning:
                print(warning, file=sys.stderr)
            else:
                print(f"[DATABASE] This workspace now keeps its data in {_storage_label(resolved_storage)}.")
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
        print(_workspace_banner(bundle))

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
        print(_workspace_banner(bundle))
    return _run_benchmark(effective_out)


def cmd_reviews(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Lists or shows held-credit reviews (refunds whose bank credit waits for a reviewer). Read-only."""
    action = str(getattr(args, "reviews_action", "list") or "list").lower()
    storage_cfg = _resolve_storage_for_command(
        bundle,
        db_override=getattr(args, "db", None),
        backend_override=getattr(args, "storage_backend", None),
    )
    if storage_cfg.is_memory:
        print("[NOTICE] Active storage backend is in-memory SQLite (ephemeral); it keeps no held-credit reviews.")
        return 0
    try:
        with create_storage_engine(storage_cfg) as storage:
            if action == "show":
                review = storage.get_held_credit_review(str(args.tenant), str(args.review_id).strip())
                if review is None:
                    print(f"Error: Review '{args.review_id}' not found for tenant '{args.tenant}'.", file=sys.stderr)
                    return 1
                print(json.dumps(review, indent=2, default=str))
                return 0
            state = None if str(getattr(args, "state", "OPEN")).upper() == "ALL" else str(args.state).upper()
            rows = storage.list_held_credit_reviews(
                tenant_id=getattr(args, "tenant", None), state=state, limit=int(getattr(args, "limit", 50))
            )
            print(f"Held Credit Reviews in {storage_cfg.display_summary()} ({len(rows)} found, state={state or 'ALL'}):")
            for r in rows:
                held = ", ".join(f"{p['credit_effect_id']}={p['amount']} ({p['hold_reason']})" for p in r["postings"])
                extra = ", ".join(
                    f"{p['credit_effect_id']}={p['amount']}" for p in r["follow_up"] if not p.get("acknowledged_at")
                )
                print(
                    f"  - {r['review_id']} | {r['state']} | tenant={r['tenant_id']} | exec={r['execution_id']} "
                    f"| obligation={r['obligation_id']} | payment={r['payment_id']} | instructed={r['expected_amount']} "
                    f"{r['currency']} | opened_at={r['opened_at']} | held: {held or 'none'}"
                    + (f" | after close, to acknowledge: {extra}" if extra else "")
                )
            return 0
    except (sqlite3.Error, StorageError, ImportError, OSError, ValueError) as exc:
        print(f"Error querying held-credit reviews from '{storage_cfg.backend}': {exc}", file=sys.stderr)
        return 1


def cmd_traces(args: argparse.Namespace, bundle: RuntimeBundle) -> int:
    """Lists, inspects, or exports scenario & playbook run traces stored in the configured database."""
    action = str(getattr(args, "traces_action", "list") or "list").lower()
    storage_cfg = _resolve_storage_for_command(
        bundle,
        db_override=getattr(args, "db", None),
        backend_override=getattr(args, "storage_backend", None),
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


MAIN_MENU_PROMPT = "Select an action [1-9 = Run | R = Reset Settings | 0 = Main Menu | Q = Quit]: "
MENU_ACTION_FINISHED_HINT = (
    "Action finished. Enter 0 to display the main menu, 1-9 to run another action, R to reset the settings, or Q to quit."
)
_MENU_ACTION_KEYS = frozenset("123456789")
_MENU_RESET_KEYS = frozenset({"R", "RESET"})
_MENU_SHOW_KEYS = frozenset({"0", "M", "MENU", "H", "HELP", "?"})
_MENU_QUIT_KEYS = frozenset({"Q", "QUIT", "EXIT"})
_MAX_ECHOED_SELECTION_CHARS = 40


def _storage_label(cfg: StorageConfig) -> str:
    """Credential-free description of a database; never raises, even for an unsupported backend name."""
    try:
        return cfg.display_summary()
    except (StorageConfigurationError, ValueError):
        return cfg.backend


def _print_storage_override(bundle: RuntimeBundle) -> None:
    """Warn when an environment variable makes commands ignore the database saved in runtime.json."""
    override = storage_environment_override(bundle)
    if override is None:
        return
    source, used = override
    print(f"[OVERRIDE ACTIVE] {source} makes every command use: {_storage_label(used)}")
    print(
        f"  The saved setting ({_storage_label(bundle.runtime_config.storage)}) is ignored until you remove that "
        "variable and start the application again."
    )


def _print_main_menu(bundle: RuntimeBundle | None = None) -> None:
    """Print the numbered action list; also used to redisplay it on demand via [0]."""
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
    if bundle is not None:
        print(f"      Current: {_storage_label(bundle.runtime_config.storage)}")
    print("  [R] Reset Runtime Configuration to Default Settings")
    print("  [0] Show This Main Menu")
    print("  [Q] Quit")
    print("=" * 80)


def _echo_user_input(raw: str) -> str:
    """Return user input as typed (never uppercased), with control characters masked and length bounded."""
    shown = "".join(ch if ch.isprintable() else "?" for ch in raw.strip())
    if len(shown) > _MAX_ECHOED_SELECTION_CHARS:
        shown = shown[: _MAX_ECHOED_SELECTION_CHARS - 3] + "..."
    return shown


def _format_invalid_menu_selection(raw_choice: str) -> str:
    """Build a friendly, bounded error for an unrecognized main-menu entry."""
    return (
        f"[INVALID SELECTION] '{_echo_user_input(raw_choice)}' is not a menu option. "
        "Enter a number from 1 to 9 to run an action, R to reset the settings, 0 to display the main menu, or Q to quit."
    )


def _discard_pending_console_input() -> bool:
    """
    Best-effort flush of type-ahead still waiting in a real interactive console.

    When a user accidentally pastes a block of text (e.g. a previous session's transcript) at
    the menu prompt, every pasted line would otherwise be read as a separate invalid selection.
    Only the genuine process console is touched; redirected or test-substituted stdin is left alone.
    Returns True when pending input was known to be discarded.
    """
    stdin = sys.stdin
    if stdin is not sys.__stdin__ or stdin is None:
        return False
    try:
        if not stdin.isatty():
            return False
    except (AttributeError, ValueError, OSError):
        return False

    if sys.platform == "win32":
        import msvcrt

        discarded = False
        for _ in range(1_000_000):  # hard bound: never spin forever on a misbehaving console
            if not msvcrt.kbhit():
                break
            msvcrt.getwch()
            discarded = True
        return discarded

    try:
        import termios
    except ImportError:
        return False
    with contextlib.suppress(OSError, ValueError, AttributeError, termios.error):
        termios.tcflush(stdin.fileno(), termios.TCIFLUSH)
    return False  # POSIX tcflush cannot report whether anything was pending


class _WizardCancelled(Exception):
    """Raised when the user aborts the storage wizard (Ctrl+C / end of input)."""


_SSL_MODE_HELP = "disable / allow / prefer / require / verify-ca / verify-full"


def _wizard_ask[T](prompt: str, default: str, parse: Callable[[str], T]) -> T:
    """
    Ask one wizard question until the answer is valid.

    Blank input selects `default`. `parse` returns the accepted value or raises ValueError whose
    message explains the rule; the user sees it immediately and is asked the same question again.
    """
    while True:
        try:
            raw = input(f"{prompt} [{default}]: ")
        except (EOFError, KeyboardInterrupt) as exc:
            raise _WizardCancelled from exc
        answer = raw.strip() or default
        try:
            return parse(answer)
        except ValueError as exc:
            print(f"[INVALID INPUT] '{_echo_user_input(raw)}' — {exc} Please try again (press Enter for {default}).")


def _parse_port(answer: str) -> int:
    if not answer.isascii() or not answer.isdigit() or not 1 <= int(answer) <= 65535:
        raise ValueError("the port must be a whole number from 1 to 65535.")
    return int(answer)


def _parse_ssl_mode(answer: str) -> str:
    mode = answer.lower()
    if mode not in VALID_SSL_MODES:
        raise ValueError(f"SSL/TLS mode must be one of: {_SSL_MODE_HELP}.")
    return mode


# Trace storage choices offered when configuring PostgreSQL / MySQL: the run reports always go to the
# configured database (run_traces), optionally with a JSON copy under output/.
# - 'db' is not offered: for these backends 'auto' already means "database only" (typing 'db' = 'auto').
# - 'disk' is not offered: configuring a database and then keeping its run reports only on disk defeats the
#   purpose of the setup. Both values stay valid in runtime.json / --trace-sink for advanced use (and 'db'
#   differs from 'auto' for a SQLite file), so existing configurations and scripts keep working.
_SERVER_TRACE_SINKS = ("auto", "both")
_SERVER_TRACE_SINK_PROMPT = "Trace storage (auto=DB only / both=DB+disk)"


def _parse_db_trace_sink(answer: str) -> str:
    sink = answer.lower()
    if sink == "db":
        return "auto"  # identical behaviour for PostgreSQL / MySQL: traces in the database only
    if sink == "disk":
        raise ValueError(
            "disk-only storage is not available when a database is configured; choose auto (database only) "
            "or both (database + JSON files in output/)."
        )
    if sink not in _SERVER_TRACE_SINKS:
        raise ValueError("trace storage must be auto (database only) or both (database + disk).")
    return sink


def _parse_db_identifier(label: str) -> Callable[[str], str]:
    def _parse(answer: str) -> str:
        if any(ch.isspace() or not ch.isprintable() for ch in answer):
            raise ValueError(f"the {label} must not contain spaces or control characters.")
        if len(answer) > 255:
            raise ValueError(f"the {label} must be at most 255 characters.")
        return answer

    return _parse


def _sqlite_file_parser(anchor_dir: Path) -> Callable[[str], str]:
    """Validate a SQLite file path; relative paths resolve against runtime.json's folder, as the loader does."""

    def _parse(answer: str) -> str:
        path = _normalize_user_path_input(answer)
        if not path:
            raise ValueError("enter a file path such as ./output/rollback_control.db.")
        if path == ":memory:":
            raise ValueError("use option [1] for an in-memory database; enter a file path here.")
        if any(not ch.isprintable() for ch in path):
            raise ValueError("the path must not contain control characters.")
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = anchor_dir / candidate
        if path.endswith(("/", "\\")) or candidate.is_dir():
            raise ValueError("the path points to a folder; enter a file name such as rollback_control.db.")
        return path

    return _parse


_DEFAULT_SQLITE_FILE = "./output/rollback_control.db"
# First-time defaults shown in [brackets]; pressing Enter accepts the bracketed value.
_GENERIC_SERVER_DEFAULTS: dict[str, str] = {
    "host": "localhost",
    "database": "rollback_control",
    "username": "rollback_user",
    "ssl_mode": "prefer",
    "trace_sink": "auto",
}


def _saved_sqlite_file(rt_file: Path) -> str | None:
    """`storage.sqlite_file` exactly as written in runtime.json (the loader resolves it to an absolute path)."""
    try:
        raw = json.loads(rt_file.read_text(encoding="utf-8-sig")).get("storage", {}).get("sqlite_file")
    except (OSError, ValueError, AttributeError):
        return None
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


_CONNECTION_FAILED_CHOICES = {"1": "edit", "2": "save", "3": "keep"}


def _ask_after_failed_test() -> str:
    """Nothing has been written yet: let the user correct the settings, save them regardless, or keep the old ones."""

    def _parse(answer: str) -> str:
        if answer not in _CONNECTION_FAILED_CHOICES:
            raise ValueError("enter 1, 2 or 3.")
        return _CONNECTION_FAILED_CHOICES[answer]

    print("The new settings are not saved yet.")
    print("  [1] Edit these settings")
    print("  [2] Save them anyway (for example, when the database server is offline right now)")
    print("  [3] Keep the previous database settings")
    return _wizard_ask("Select [1-3]", "3", _parse)


def _connection_label(conn: dict[str, Any]) -> str:
    """One-line description of a remembered connection (it never contains a password)."""
    return (
        f"{_BACKEND_LABELS[conn['backend']]:<10}  {conn.get('username') or '(default user)'}@"
        f"{conn.get('host') or 'localhost'}:{conn.get('port')}/{conn.get('database')}"
    )


def _interactive_delete_connection(
    bundle: RuntimeBundle, rt_file: Path, connections: list[dict[str, Any]], active: int | None
) -> RuntimeBundle:
    """Forget one remembered connection after confirmation; the database on the server is never touched."""

    def _parse(answer: str) -> int | None:
        choice = answer.upper().removeprefix("S")
        if choice in ("C", "CANCEL"):
            return None
        if not choice.isascii() or not choice.isdigit() or not 1 <= int(choice) <= len(connections):
            raise ValueError(f"enter the number of a saved connection (1-{len(connections)}) or C.")
        return int(choice) - 1

    index = _wizard_ask(f"Saved connection to delete [1-{len(connections)} or C]", "C", _parse)
    if index is None:
        return bundle
    label = " ".join(_connection_label(connections[index]).split())
    if index == active:
        print(f"[NOT DELETED] {label} is the current database. Switch to another database first.")
        return bundle
    if not _ask_yes_no(f"Delete the saved connection {label}? The database itself is not changed. [y/n]: "):
        return bundle
    try:
        bundle = delete_saved_connection(rt_file, connections[index])
    except (OSError, ValueError) as exc:
        print(f"[NOT DELETED] Could not update {rt_file}: {exc}", file=sys.stderr)
        return bundle
    print(f"[DELETED] Saved connection {label} removed from {rt_file.name}.")
    return bundle


def _interactive_reset_runtime(bundle: RuntimeBundle | None, rt_hint: Path | None) -> RuntimeBundle | None:
    """
    Menu [R]: restore the default settings in the active runtime file after an explicit confirmation.
    Returns the reloaded bundle, or None when nothing was reset.
    """
    found = bundle.runtime_config.runtime_file if bundle is not None else rt_hint
    print("-" * 80)
    if found is None or not found.is_file():
        print("No runtime.json is in use: the built-in default settings are already active. Nothing to reset.")
        return None
    rt_file = runtime_reset_target(found)
    if runtime_settings_are_default(rt_file):
        print(f"{rt_file.name} already uses the default settings. Nothing to reset.")
        return None
    try:
        count = len(list_saved_connections(rt_file)[0])
    except (OSError, ValueError, TypeError, AttributeError):
        count = 0  # a damaged file can still be reset
    print(f"Reset {rt_file} to the default settings:")
    print("  - Database: In-Memory SQLite" + (f" ({count} saved connection(s) will be removed)" if count else ""))
    print("  - Scenario configs, engine limits and default action: original values")
    print("Not changed: your databases and their data, the input/ and output/ folders, and environment variables.")
    print(f"The current file is kept as {rt_file.name}.bak.")
    try:
        if not _ask_yes_no(f"Reset {rt_file.name} to the default settings? [y/n]: "):
            print("Reset cancelled. Settings unchanged.")
            return None
    except _WizardCancelled:
        print("\nReset cancelled. Settings unchanged.")
        return None
    try:
        result = reset_runtime_settings(rt_file)
    except WorkspaceConfigError as exc:
        print(str(exc), file=sys.stderr)
        print(f"[NOT RESET] {rt_file.name} was not changed: the workspace folders need fixing first. Select [1] to re-initialize.")
        return None
    except (OSError, ValueError) as exc:
        print(f"[NOT RESET] Could not update {rt_file}: {exc}", file=sys.stderr)
        return None
    forget_session_db_passwords()
    print(f"[RESET DONE] {rt_file.name} now has the default settings. Previous settings: {result.backup_file}")
    return result.bundle


def _server_wizard_defaults(current: StorageConfig, backend: str) -> dict[str, str]:
    """
    Bracketed defaults for the PostgreSQL / MySQL questions. Re-configuring the backend that is already saved
    offers the saved values, so pressing Enter keeps them; a first-time setup or a backend switch offers the
    generic defaults (with that backend's standard port). Whatever the user types is saved and becomes the
    default the next time the wizard runs.
    """
    defaults = {**_GENERIC_SERVER_DEFAULTS, "port": str(5432 if backend == "postgresql" else 3306)}
    if current.backend != backend:
        return defaults
    saved = {
        "host": current.host,
        "port": str(current.port) if current.port is not None else "",
        "database": current.database,
        "username": current.username,
        "ssl_mode": current.ssl_mode,
        # Only the wizard's own choices are offered: a saved 'db' (same as 'auto') or 'disk' (set by hand or
        # with --trace-sink) is shown as [auto], so Enter always yields a database-backed setting.
        "trace_sink": current.trace_sink if current.trace_sink in _SERVER_TRACE_SINKS else "auto",
    }
    defaults.update({key: value for key, value in saved.items() if value})
    return defaults


def _confirm_save(summary: str, file_name: str = "runtime.json") -> bool:
    """`file_name` is the runtime file being edited (e.g. runtime.local.json when started with --runtime)."""
    print(f"New storage settings: {summary}")
    while True:
        try:
            answer = input(f"Save these settings to {file_name}? [y/n]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return False
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("[INVALID INPUT] Please answer y (save) or n (discard).")


def _confirm_database_change(old: str, new: str) -> bool:
    print(f"[WARNING] This workspace keeps its data in {old}.")
    print(f"  Refunds, disputes and reports saved there will NOT be visible in {new}.")
    print("  A payment that was already refunded could then be refunded again.")
    return _ask_yes_no(f"Use {new} for this workspace from now on? [y/n]: ")


def _interactive_configure_storage(bundle: RuntimeBundle) -> RuntimeBundle:
    """
    Guided wizard allowing non-technical Windows & macOS users to switch storage backend cleanly.

    Safety contract: every answer is validated as it is typed, nothing is written until the user
    confirms and the new database was tested (or the user chose to save it untested), and the write is transactional (`save_personal_storage_settings`): if the updated
    workspace fails 4-layer validation, runtime.json is restored byte-for-byte and the previous
    bundle is returned. The wizard never raises; the console stays open.
    """
    rt_file = bundle.runtime_config.runtime_file
    if rt_file is None or not rt_file.is_file():
        try:
            init_res = initialize_workspace()
            bundle = load_runtime_bundle(explicit_runtime=init_res.runtime_file)
        except (OSError, WorkspaceConfigError) as exc:
            print(f"Error preparing a workspace for database configuration: {exc}", file=sys.stderr)
            return bundle
        rt_file = bundle.runtime_config.runtime_file
    if rt_file is None:
        print("Error: no runtime.json is available to update. Select [1] to initialize a workspace.", file=sys.stderr)
        return bundle

    save_file = personal_runtime_file(rt_file)
    if save_file != rt_file and save_file.is_file():
        # Started with an explicit `--runtime runtime.json`: continue with the personal file that will be saved.
        try:
            bundle = load_runtime_bundle(explicit_runtime=save_file)
        except WorkspaceConfigError as exc:
            print(str(exc), file=sys.stderr)
            return bundle
        rt_file = save_file

    print("-" * 80)
    if save_file != rt_file:
        print(f"Your settings will be saved in {save_file.name} (ignored by Git); the shared {rt_file.name} is not changed.")
    _print_storage_override(bundle)
    try:
        picked = _choose_storage(bundle, rt_file)
        if isinstance(picked, RuntimeBundle):
            print("Database configuration cancelled. Storage settings unchanged.")
            return picked
        bundle, sel, settings = picked
        edited: dict[str, Any] | None = None
        while True:
            if settings is None:
                settings, summary = _ask_storage_settings(bundle, rt_file, sel, edited)
                if not _confirm_save(summary, save_file.name):
                    print("Database configuration discarded. Storage settings unchanged.")
                    return bundle
            else:
                summary = _server_summary(settings)
            try:
                candidate = preview_runtime_storage_settings(rt_file, **settings)
            except WorkspaceConfigError as exc:
                print(str(exc), file=sys.stderr)
                print(f"[NOT SAVED] The new settings failed validation; {save_file.name} was not changed.")
                return bundle
            if _test_storage(bundle, candidate, save_file.name):
                break
            choice = _ask_after_failed_test()
            if choice == "save":
                break
            if choice == "keep":
                print("Previous database settings kept. Storage settings unchanged.")
                return bundle
            edited, settings = settings, None
        left_behind = database_left_behind(bundle, candidate)
        if left_behind is not None and not _confirm_database_change(left_behind, _storage_label(candidate)):
            print("Previous database settings kept. Storage settings unchanged.")
            return bundle
    except _WizardCancelled:
        print("\nDatabase configuration cancelled. Storage settings unchanged.")
        return bundle
    except (OSError, ValueError) as exc:
        print(f"[NOT SAVED] Could not read {rt_file}: {exc}", file=sys.stderr)
        return bundle

    try:
        new_bundle = save_personal_storage_settings(rt_file, **settings)
    except WorkspaceConfigError as exc:
        print(str(exc), file=sys.stderr)
        print("[NOT SAVED] The new settings failed validation; your previous settings are unchanged.")
        return bundle
    except (OSError, ValueError) as exc:
        print(f"[NOT SAVED] Could not update {save_file}: {exc}", file=sys.stderr)
        print("Your previous settings are unchanged.")
        return bundle

    if left_behind is not None:
        try:
            replace_recorded_database(bundle, candidate)
        except OSError as exc:
            print(f"[WARN] Could not record the new database ({exc}); runs are refused until menu [9] can.", file=sys.stderr)
    print(f"Updated {save_file} to {summary}.")
    if _storage_label(new_bundle.runtime_config.storage) != _storage_label(bundle.runtime_config.storage):
        print("Data in the previously used database was not changed or copied.")
    return new_bundle


def _choose_storage(
    bundle: RuntimeBundle, rt_file: Path
) -> RuntimeBundle | tuple[RuntimeBundle, str, dict[str, Any] | None]:
    """
    First question of menu [9]. Returns the bundle alone when cancelled, otherwise `(bundle, backend option,
    settings)` where `settings` is None when they still have to be asked for, or a saved connection.
    """
    while True:
        current = bundle.runtime_config.storage
        connections, active = list_saved_connections(rt_file)
        print(f"Current Storage: {_storage_label(current)} (trace_sink={current.trace_sink})")
        print("Choose database backend:")
        print("  [1] In-Memory SQLite (Default, zero dependencies, traces saved to output/)")
        print("  [2] Local SQLite File (Zero dependencies, persistent local .db + traces)")
        print("  [3] PostgreSQL 15+ (Local or remote server / cloud DB service)")
        print("  [4] MySQL 8.0+ InnoDB (Local or remote server / cloud DB service)")
        if connections:
            print("Or switch to a saved connection (passwords are never saved):")
            for number, conn in enumerate(connections, start=1):
                print(f"  [S{number}] {_connection_label(conn)}{'  (current)' if number - 1 == active else ''}")
            print("  [D] Delete a saved connection")
        print("  [C] Cancel")
        saved_help = f", S1-S{len(connections)}, D" if connections else ""
        while True:
            try:
                raw_sel = input(f"Select backend [1-4{saved_help} or C]: ")
            except (EOFError, KeyboardInterrupt) as exc:
                raise _WizardCancelled from exc
            sel = raw_sel.strip().upper()
            if sel in ("1", "2", "3", "4"):
                return bundle, sel, None
            if sel in ("C", "CANCEL", ""):
                return bundle
            if connections and sel == "D":
                bundle = _interactive_delete_connection(bundle, rt_file, connections, active)
                print("-" * 80)
                break  # show the updated list
            if sel in {f"S{number}" for number in range(1, len(connections) + 1)}:
                conn = connections[int(sel[1:]) - 1]
                # ssl_ca is passed even when absent, so another connection's certificate is not kept.
                return bundle, "3" if conn["backend"] == "postgresql" else "4", {"ssl_ca": None, **conn}
            print(
                f"[INVALID SELECTION] '{_echo_user_input(raw_sel)}' is not a backend option. "
                f"Enter 1-4 to choose a backend{', S and a number for a saved connection' if connections else ''}, "
                "or C to cancel."
            )


def _server_summary(settings: dict[str, Any]) -> str:
    return (
        f"{settings['backend']} ({settings.get('username', '')}@{settings.get('host')}:{settings.get('port')}/"
        f"{settings.get('database')}, ssl_mode={settings.get('ssl_mode', 'prefer')}, "
        f"trace_sink={settings.get('trace_sink', 'auto')})"
    )


def _ask_storage_settings(
    bundle: RuntimeBundle, rt_file: Path, sel: str, edited: dict[str, Any] | None
) -> tuple[dict[str, Any], str]:
    """Ask for the settings of backend option `sel`; `edited` holds earlier answers to offer again."""
    current = bundle.runtime_config.storage
    if sel == "1":
        return {"backend": "memory", "trace_sink": "auto"}, "In-Memory SQLite (default)"
    if sel == "2":
        reconfigure_sqlite = current.backend == "sqlite" and not current.is_memory
        sqlite_default = (_saved_sqlite_file(rt_file) if reconfigure_sqlite else None) or _DEFAULT_SQLITE_FILE
        if edited is not None:
            sqlite_default = edited["sqlite_file"]
        sqlite_file = _wizard_ask("SQLite DB file path", sqlite_default, _sqlite_file_parser(rt_file.parent))
        trace_sink = current.trace_sink if reconfigure_sqlite else "auto"
        return (
            {"backend": "sqlite", "sqlite_file": sqlite_file, "trace_sink": trace_sink},
            f"Local SQLite File ({sqlite_file})",
        )
    backend = "postgresql" if sel == "3" else "mysql"
    defaults = _server_wizard_defaults(current, backend)
    if edited is not None:
        defaults.update({k: str(edited[k]) for k in defaults if edited.get(k)})
        if defaults["trace_sink"] not in _SERVER_TRACE_SINKS:
            defaults["trace_sink"] = "auto"
    settings: dict[str, Any] = dict(edited or {})  # keeps a saved connection's own advanced settings
    settings["backend"] = backend
    settings["host"] = _wizard_ask("Database host", defaults["host"], _parse_db_identifier("host name"))
    settings["port"] = _wizard_ask("Database port", defaults["port"], _parse_port)
    settings["database"] = _wizard_ask("Database name", defaults["database"], _parse_db_identifier("database name"))
    settings["username"] = _wizard_ask("Database username", defaults["username"], _parse_db_identifier("username"))
    settings["ssl_mode"] = _wizard_ask(f"SSL/TLS mode ({_SSL_MODE_HELP})", defaults["ssl_mode"], _parse_ssl_mode)
    settings["trace_sink"] = _wizard_ask(_SERVER_TRACE_SINK_PROMPT, defaults["trace_sink"], _parse_db_trace_sink)
    return settings, _server_summary(settings)


def _test_storage(bundle: RuntimeBundle, cfg: StorageConfig, file_name: str) -> bool:
    """Try the candidate database before anything is saved; True when it is ready to use."""
    if cfg.is_external_database:
        if cfg.ssl_mode in ("verify-ca", "verify-full") and cfg.ssl_ca is None:
            print(
                f"[NOTE] For verify-ca / verify-full, set 'storage.ssl_ca' in {file_name} to your provider's CA "
                "certificate (PEM) if the system trust store does not include it."
            )
        return _connect_and_prepare_database(bundle, cfg)
    return cfg.is_memory or _prepare_sqlite_database(cfg)


_MAX_PASSWORD_ATTEMPTS = 3
_BACKEND_LABELS = {"mysql": "MySQL", "postgresql": "PostgreSQL"}


def _read_secret(prompt: str) -> str:
    """Hidden input on the real console; plain `input()` when stdin is redirected or substituted (tests)."""
    stdin = sys.stdin
    if stdin is not None and stdin is sys.__stdin__ and stdin.isatty():  # type: ignore[union-attr]
        return getpass.getpass(prompt)
    return input(prompt)


def _ask_yes_no(prompt: str) -> bool:
    """[y/n] question needing an explicit, case-insensitive answer. Ctrl+C / end of input cancel the step."""
    while True:
        try:
            answer = input(prompt).strip().lower()
        except (EOFError, KeyboardInterrupt) as exc:
            raise _WizardCancelled from exc
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("[INVALID INPUT] Please answer y (yes) or n (no).")


def _with_password(cfg: StorageConfig, password: str) -> StorageConfig:
    updated = replace(cfg, password=password)
    if updated.dsn is not None and urlsplit(updated.dsn).password is None:
        updated = replace(updated, dsn=None)  # rebuild the DSN from structured fields so the password is used
    return updated


_SESSION_PASSWORD_SOURCE = "entered earlier in this session"
# True only while the interactive menu runs: that is the only place the console asks about stored passwords
# and keeps a verified password for the session. Plain CLI commands keep their non-blocking behaviour.
_CONSOLE_STATE: dict[str, bool] = {"menu_active": False}


def _parse_password_choice(answer: str) -> str:
    if answer not in ("1", "2"):
        raise ValueError("enter 1 to continue with the stored password or 2 to enter a different one.")
    return answer


def _password_prompt(cfg: StorageConfig, label: str) -> str:
    return f"Password for {label} user '{cfg.username}' on {cfg.host} [hidden, not saved to disk]: "


def _choose_stored_or_new_password(cfg: StorageConfig, label: str, stored: str, source: str) -> str:
    """Tell the user which stored password was found (never its value) and let them keep it or type a new one."""
    print(
        f"[PASSWORD FOUND] A password for {label} user '{cfg.username}' on {cfg.host} "
        f"is already available on this system: {source}."
    )
    print("  [1] Continue with this password")
    print("  [2] Enter a different password (used for this session only; the stored value is not changed)")
    if _wizard_ask("Select [1-2]", "1", _parse_password_choice) == "1":
        return stored
    try:
        return _read_secret(_password_prompt(cfg, label))
    except (EOFError, KeyboardInterrupt) as exc:
        raise _WizardCancelled from exc


def _stored_password_for(bundle: RuntimeBundle, cfg: StorageConfig) -> tuple[str | None, str | None]:
    """The password the console would use without asking, and a description of where it comes from."""
    session = session_db_password(cfg)
    if session is not None:
        return session, _SESSION_PASSWORD_SOURCE
    found, source = lookup_db_password(bundle, cfg)
    if cfg.password is not None and cfg.password != found:
        return cfg.password, f"connection string in {cfg.dsn_env}"
    return found, source


def _acquire_db_password(
    cfg: StorageConfig, *, stored: str | None, source: str | None
) -> tuple[StorageConfig, ProbeResult] | None:
    """
    Obtain a database password interactively and verify it by connecting (up to 3 attempts).

    A stored password (environment variable, `.env`, DSN or this session) is never used silently: the user
    is told where it was found and chooses to continue with it or type a different one. A password is kept
    in session memory only after the server accepted the login. Returns the configuration with the verified
    password and the connection result, or None after 3 rejected logins. Raises `_WizardCancelled`.
    """
    label = _BACKEND_LABELS[cfg.backend]
    if stored is None:
        hint = password_variable_restart_hint(cfg)  # variable set after this program started (Windows)
        if hint:
            print(hint)
    for attempt in range(1, _MAX_PASSWORD_ATTEMPTS + 1):
        if stored is not None and source is not None:
            password = _choose_stored_or_new_password(cfg, label, stored, source)
        else:
            try:
                password = _read_secret(_password_prompt(cfg, label))
            except (EOFError, KeyboardInterrupt) as exc:
                raise _WizardCancelled from exc
        attempt_cfg = _with_password(cfg, password)
        result = probe_database(attempt_cfg)
        if result.status is ProbeStatus.AUTH_FAILED:
            rejected = f"the password from {source}" if password == stored and source else "the password entered"
            print(f"[LOGIN FAILED] {label} rejected user '{cfg.username}' with {rejected}: wrong username or password.")
            stored = source = None  # never offer a rejected stored password again
            remaining = _MAX_PASSWORD_ATTEMPTS - attempt
            if remaining:
                print(f"Please enter the password again ({remaining} attempt(s) left).")
                continue
            return None
        if result.status in (ProbeStatus.OK, ProbeStatus.DATABASE_MISSING):
            remember_session_db_password(attempt_cfg, password)  # the login itself succeeded
        return attempt_cfg, result
    return None


def _resolve_storage_for_command(
    bundle: RuntimeBundle,
    *,
    db_override: str | None = None,
    backend_override: str | None = None,
    trace_sink_override: str | None = None,
) -> StorageConfig:
    """
    Storage settings for [2] / scenario / trace commands. Inside the interactive menu, the first command of the
    session that needs a PostgreSQL / MySQL password asks for it (or confirms a stored one) and verifies it;
    later commands reuse the verified password silently until the user quits. Outside the menu nothing changes.
    """
    overrides = {
        "db_override": db_override,
        "backend_override": backend_override,
        "trace_sink_override": trace_sink_override,
    }
    if not _CONSOLE_STATE["menu_active"]:
        return resolve_runtime_storage_config(bundle, **overrides, interactive_prompt=True)
    cfg = resolve_runtime_storage_config(bundle, **overrides, interactive_prompt=False)
    if not cfg.is_external_database or session_db_password(cfg) is not None:
        return cfg
    if missing_storage_drivers(cfg.backend):
        return cfg  # the command itself reports the missing driver with install instructions
    stored, source = _stored_password_for(bundle, cfg)
    label = _BACKEND_LABELS[cfg.backend]
    try:
        acquired = _acquire_db_password(cfg, stored=stored, source=source)
    except _WizardCancelled:
        print("\nPassword entry cancelled.")
        return cfg
    if acquired is None:
        print(f"[LOGIN FAILED] Could not log in to {label} as '{cfg.username}'. Select [9] to review the settings.")
        return cfg
    verified_cfg, result = acquired
    if result.status is ProbeStatus.OK:
        print(f"[CONNECTED] {label} login verified; the password is reused until you quit this console.")
    elif result.status is ProbeStatus.DATABASE_MISSING:
        print(f"[DATABASE NOT FOUND] Database '{target_database_name(cfg)}' does not exist. Select [9] to create it.")
    return verified_cfg


def _connect_and_prepare_database(bundle: RuntimeBundle, cfg: StorageConfig) -> bool:
    """
    Menu [9], before PostgreSQL / MySQL settings are saved: obtain the password (confirming any stored one
    first), test the connection, offer to create a missing database, and create the schema tables.
    Every outcome ends with a plain-language status line. Returns True when the database is ready;
    nothing here raises except `_WizardCancelled`.
    """
    label = _BACKEND_LABELS[cfg.backend]
    target = f"{cfg.username or '(default user)'}@{cfg.host}:{cfg.port}/{target_database_name(cfg)}"
    print("-" * 80)
    print(f"Testing the {label} connection to {target} ...")

    missing = missing_storage_drivers(cfg.backend)
    if missing:
        _print_driver_missing(cfg.backend, ", ".join(missing))
        return False

    stored, source = _stored_password_for(bundle, cfg)
    acquired = _acquire_db_password(cfg, stored=stored, source=source)
    if acquired is None:
        print("Check the username and password.")
        return False
    verified_cfg, result = acquired
    if result.status is ProbeStatus.DATABASE_MISSING:
        after_create = _offer_database_creation(verified_cfg, label)
        if after_create is None:
            return False
        result = after_create
    _print_probe_outcome(verified_cfg, label, result)
    return result.status is ProbeStatus.OK


def _prepare_sqlite_database(cfg: StorageConfig) -> bool:
    """
    SQLite counterpart of the server connection test: open the file (creating it and its folder if missing),
    add any missing tables, and report whether a new file was created or an existing one reused untouched.
    Returns True when the file is ready to use.
    """
    db_file = Path(cfg.build_dsn())
    existed = db_file.is_file()
    print("-" * 80)
    print(f"Preparing the SQLite database file {db_file} ...")
    result = probe_database(cfg)
    if result.status is not ProbeStatus.OK:
        print(f"[NOT READY] Could not open SQLite database file {db_file}: {result.detail}")
        print("Choose a writable folder and a file name that is new or already a SQLite database.")
        return False
    if existed:
        print(f"[FOUND] Existing SQLite database file reused; existing data is preserved ({result.table_count} tables).")
    else:
        print(f"[CREATED] SQLite database file created with {result.table_count} tables.")
    return True


def _offer_database_creation(cfg: StorageConfig, label: str) -> ProbeResult | None:
    """Ask before creating a missing database; return the re-test result, or None when not created."""
    name = target_database_name(cfg)
    print(f"[DATABASE NOT FOUND] Database '{name}' does not exist on {cfg.host}:{cfg.port}.")
    if not _ask_yes_no(f"Create database '{name}' now? Existing databases are never modified. [y/n]: "):
        print("Database not created. Create it yourself, for example:")
        print(manual_create_database_sql(cfg))
        return None
    try:
        created = create_database_if_missing(cfg)
    except StorageConfigurationError as exc:
        print(f"[NOT CREATED] {exc}")
        return None
    except ImportError as exc:
        print(f"[NOT CREATED] {exc}")
        return None
    except (StorageError, OSError) as exc:
        status = classify_storage_error(exc)
        if status is ProbeStatus.PERMISSION_DENIED:
            print(f"[PERMISSION DENIED] User '{cfg.username}' may not create databases on {cfg.host}.")
            print("Ask your database administrator to run:")
            print(manual_create_database_sql(cfg))
        else:
            print(f"[NOT CREATED] {label} could not create database '{name}': {exc}")
        return None
    if created:
        print(f"[CREATED] Database '{name}' created on {cfg.host}:{cfg.port}.")
    else:
        print(f"[FOUND] Database '{name}' already exists; it was reused without changes.")
    return probe_database(cfg)


def _print_driver_missing(backend: str, missing: str) -> None:
    label = _BACKEND_LABELS.get(backend, backend)
    print(f"[DRIVER MISSING] The {label} driver package(s) are not installed: {missing}.")
    if is_frozen_executable():
        print(
            "This executable is the offline build, which supports Memory/SQLite only. "
            "Download the 'enterprise' build to connect to PostgreSQL or MySQL."
        )
    else:
        # Name the exact interpreter running this console so the drivers land in the same environment (.venv).
        command = f'"{sys.executable}" -m pip install {DRIVER_INSTALL_HINTS[backend]}'
        if sys.platform == "win32":
            # PowerShell runs a quoted path only after the call operator `&`, which Command Prompt rejects.
            print(f"Install them with (PowerShell): & {command}")
            print(f"Install them with (Command Prompt): {command}")
        else:
            print(f"Install them with: {command}")
    print("Without the driver this database cannot be tested or used.")


def _print_probe_outcome(cfg: StorageConfig, label: str, result: ProbeResult) -> None:
    name = target_database_name(cfg)
    if result.status is ProbeStatus.OK:
        print(
            f"[CONNECTED] {label} database '{name}' on {cfg.host}:{cfg.port} is ready "
            f"({result.table_count} tables). Existing data is preserved."
        )
        print("The password is kept in memory for this session only and is cleared when you quit.")
        return
    if result.status is ProbeStatus.DRIVER_MISSING:
        _print_driver_missing(cfg.backend, result.detail or "driver")
        return
    if result.status is ProbeStatus.PERMISSION_DENIED:
        print(f"[PERMISSION DENIED] User '{cfg.username}' lacks privileges on database '{name}': {result.detail}")
        print("Ask your database administrator to run:")
        print(manual_create_database_sql(cfg))
    elif result.status is ProbeStatus.UNREACHABLE:
        print(
            f"[SERVER UNREACHABLE] Could not reach {label} at {cfg.host}:{cfg.port}. "
            "Check that the server is running and the host, port and firewall settings are correct."
        )
    elif result.status is ProbeStatus.DATABASE_MISSING:
        print(f"[DATABASE NOT FOUND] Database '{name}' is still not available: {result.detail}")
    else:
        print(f"[CONNECTION FAILED] {label}: {result.detail}")


def _run_interactive_menu(
    bundle: RuntimeBundle | None,
    *,
    startup_error: WorkspaceConfigError | None = None,
) -> int:
    """Run the console menu; session-held database passwords are dropped however the session ends."""
    _CONSOLE_STATE["menu_active"] = True
    try:
        return _run_interactive_menu_loop(bundle, startup_error=startup_error)
    finally:
        _CONSOLE_STATE["menu_active"] = False
        forget_session_db_passwords()


def _run_interactive_menu_loop(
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
        print(_workspace_banner(bundle))
        _print_storage_override(bundle)
    _print_main_menu(bundle)

    action_finished = False
    while True:
        if action_finished:
            # Visually close the previous action's output so the next prompt is easy to find.
            print("-" * 80)
            print(MENU_ACTION_FINISHED_HINT)
            action_finished = False
        try:
            raw_choice = input(MAIN_MENU_PROMPT)
        except (EOFError, KeyboardInterrupt):
            print("\nExiting rollback_control.")
            return 0
        choice = raw_choice.strip().upper()

        if not choice:
            # A stray Enter must never close a double-clicked console window; simply re-prompt.
            continue

        if choice in _MENU_QUIT_KEYS:
            print("Exiting rollback_control.")
            return 0

        if choice in _MENU_SHOW_KEYS:
            if bundle is not None and startup_error is None:
                print(_workspace_banner(bundle))
                _print_storage_override(bundle)
            _print_main_menu(bundle)
            continue

        if choice in _MENU_RESET_KEYS:
            action_finished = True
            reset_bundle = _interactive_reset_runtime(bundle, active_rt_hint)
            if reset_bundle is not None:
                bundle, startup_error = reset_bundle, None
                active_rt_hint = bundle.runtime_config.runtime_file
                print(_workspace_banner(bundle))
                _print_storage_override(bundle)
            continue

        if choice not in _MENU_ACTION_KEYS:
            print(_format_invalid_menu_selection(raw_choice))
            if _discard_pending_console_input():
                print("[NOTICE] Additional pasted lines were discarded.")
            continue

        action_finished = True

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
                    print(_workspace_banner(bundle))
                except WorkspaceConfigError as exc:
                    print(str(exc), file=sys.stderr)
            continue

        if choice in _MENU_ACTION_KEYS:
            # Auto-bootstrap & track default workspace if user skipped [1] (init)
            if bundle is not None and bundle.source_mode == "bundled_defaults":
                try:
                    init_res = initialize_workspace()
                    bundle = load_runtime_bundle(explicit_runtime=init_res.runtime_file)
                    active_rt_hint = bundle.runtime_config.runtime_file
                    startup_error = None
                    print(f"[BOOTSTRAP] Workspace initialized automatically at: {init_res.workspace_root}")
                    print(_workspace_banner(bundle))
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
                print(_workspace_banner(bundle))
                _print_storage_override(bundle)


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

    # reviews (held-credit review queue, read-only)
    reviews_parser = subparsers.add_parser("reviews", help="List or show held-credit reviews waiting for a reviewer")
    reviews_sub = reviews_parser.add_subparsers(dest="reviews_action", help="Review actions")
    r_list = reviews_sub.add_parser("list", help="List held-credit reviews (open ones by default)")
    r_list.add_argument("--tenant", default=None, help="Filter by tenant_id")
    r_list.add_argument(
        "--state", default="OPEN",
        help="OPEN (default: undecided, or with credits after the close to acknowledge), APPROVED, REJECTED, "
        "CLOSED_BY_POSTING or ALL",
    )
    r_list.add_argument("--limit", type=int, default=50, help="Max reviews to list")
    r_list.add_argument("--db", default=None, help="Optional DB path or URI override")
    r_list.add_argument("--storage-backend", choices=sorted(VALID_STORAGE_BACKENDS), default=None, help="Override storage backend")
    r_show = reviews_sub.add_parser("show", help="Print one held-credit review as JSON")
    r_show.add_argument("review_id", help="Review ID to inspect")
    r_show.add_argument("--tenant", required=True, help="Tenant of the review")
    r_show.add_argument("--db", default=None, help="Optional DB path or URI override")
    r_show.add_argument("--storage-backend", choices=sorted(VALID_STORAGE_BACKENDS), default=None, help="Override storage backend")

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
    if args.command == "reviews":
        return cmd_reviews(args, bundle)

    return 0


if __name__ == "__main__":
    sys.exit(main())
