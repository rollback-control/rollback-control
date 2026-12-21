"""
Dynamic Organization Workspace & Runtime Configuration Engine for rollback_control.

Provides:
- Bundler-agnostic frozen executable detection (PyInstaller & Nuitka on Windows & macOS)
- Workspace initialization & self-healing repair (`rollback-control init`)
- Deterministic 4-tier path & configuration resolution (`CLI > --runtime > Workspace > Bundled Defaults`)
- Strict 4-layer fail-closed validation with actionable, human-readable error diagnostics
- Content-addressed SHA-256 configuration provenance digests
"""

from __future__ import annotations

import contextlib
import copy
import getpass
import hashlib
import json
import os
import shutil
import stat
import string
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import rollback_control.defaults as _defaults_pkg
from rollback_control.adapters.registry import TransportPolicy
from rollback_control.core.compiler import detect_workflow_graph_cycle
from rollback_control.core.predicates import (
    FORBIDDEN_COMPLETION_PATTERNS,
    SAFE_IDENTIFIER_PATTERN,
)
from rollback_control.defaults import (
    DEFAULT_INPUT_FILES,
    load_bundled_json,
    read_bundled_text,
)
from rollback_control.scenarios.config import (
    S01DisputeConfig,
    S02ReassignmentConfig,
    S14CompensationConfig,
    S24InvalidationConfig,
    build_scenario_config,
)
from rollback_control.storage.protocol import (
    VALID_SSL_MODES,
    VALID_STORAGE_BACKENDS,
    VALID_TRACE_SINKS,
    StorageConfig,
    is_database_uri,
)

_FORMATTER = string.Formatter()

_ALLOWED_RUNTIME_TOP_KEYS = {
    "schema_version",
    "active_workspace_runtime",
    "paths",
    "storage",
    "saved_connections",
    "scenario_configs",
    "engine",
    "default_action",
}
_ALLOWED_PATHS_KEYS = {
    "configs_dir",
    "policies_dir",
    "templates_dir",
    "manifests_dir",
    "workflows_dir",
    "output_dir",
    "db_path",
}
_ALLOWED_STORAGE_KEYS = {
    "backend",
    "sqlite_file",
    "host",
    "port",
    "database",
    "username",
    "password_env",
    "dsn_env",
    "ssl_mode",
    "ssl_ca",
    "connect_timeout_sec",
    "pool_min_size",
    "pool_max_size",
    "auto_migrate",
    "trace_sink",
}
# One remembered PostgreSQL / MySQL connection in `saved_connections` (never a password, only its variable name).
_CONNECTION_KEYS = (
    "backend",
    "host",
    "port",
    "database",
    "username",
    "password_env",
    "ssl_mode",
    "ssl_ca",
    "connect_timeout_sec",
    "pool_min_size",
    "pool_max_size",
    "auto_migrate",
    "trace_sink",
)
_ALLOWED_ENGINE_KEYS = {
    "strict_manifest_freshness",
    "require_initialized_exposure",
    "max_cache_entries",
    "max_event_log_entries",
}
_ALLOWED_DEFAULT_ACTION_KEYS = {"command", "scenario", "mode", "suite"}
_FORBIDDEN_SECRET_KEY_SUBSTRINGS = ("secret", "private_key", "password", "api_key", "access_token")
_VALID_RESIDUAL_RULES = {"RETAIN_OPEN", "RETAIN_CONFLICT_BLOCKED"}
_VALID_PLAYBOOK_ACTIONS = {
    "seed_payment",
    "seed_host_account",
    "dispatch_refund",
    "inject_dispute",
    "attempt_completion_notice",
    "qualify_work_item_repair",
    "dispatch_pending_notice",
    "submit_issuer_posting",
    "dispatch_completion_notice",
}


# =============================================================================
# FROZEN BINARY vs. DEVELOPMENT IDE DETECTION
# =============================================================================
def is_frozen_executable() -> bool:
    """
    Returns True when executing as a standalone packaged binary (PyInstaller or Nuitka)
    on Windows (.exe) or Apple macOS, or when `ROLLBACK_CONTROL_ASSUME_FROZEN=1` is set in tests.
    """
    if os.environ.get("ROLLBACK_CONTROL_ASSUME_FROZEN", "").strip() == "1":
        return True
    return bool(getattr(sys, "frozen", False) or "__compiled__" in globals())


def _unwrap_macos_app_bundle_dir(exe_parent: Path) -> Path:
    """
    On Apple macOS, standalone `.app` bundles place the Mach-O binary inside
    `<host_dir>/<AppName>.app/Contents/MacOS/<binary>`. Unwraps `.app/Contents/MacOS`
    to `<host_dir>` so `input/`, `output/`, and `runtime.json` sit visibly next to
    the `.app` in Finder and never mutate a signed `.app` bundle.
    """
    if (
        exe_parent.name == "MacOS"
        and exe_parent.parent.name == "Contents"
        and exe_parent.parent.parent.name.lower().endswith(".app")
    ):
        return exe_parent.parent.parent.parent
    return exe_parent


def get_binary_host_dir() -> Path | None:
    """
    Returns the directory containing the user-facing standalone executable
    (e.g. `D:/apps/rollback_control` on Windows or `/Users/alice/apps` on macOS),
    unwrapping macOS `.app` bundles and avoiding ephemeral `--onefile` `_MEIPASS` dirs.
    """
    if not is_frozen_executable():
        return None
    override_dir = os.environ.get("ROLLBACK_CONTROL_BINARY_DIR", "").strip()
    if override_dir:
        return _unwrap_macos_app_bundle_dir(Path(override_dir).expanduser().resolve())
    compiled_meta = globals().get("__compiled__")
    containing_dir = getattr(compiled_meta, "containing_dir", None)
    if containing_dir:
        return _unwrap_macos_app_bundle_dir(Path(str(containing_dir)).resolve())
    return _unwrap_macos_app_bundle_dir(Path(sys.executable).resolve().parent)


# =============================================================================
# STRUCTURED VALIDATION DIAGNOSTICS
# =============================================================================
@dataclass(frozen=True)
class ValidationIssue:
    category: str
    location: str
    problem: str
    how_to_fix: str
    field: str | None = None


class WorkspaceConfigError(ValueError):
    """Raised when one or more workspace configuration files fail 4-layer validation."""

    def __init__(self, workspace_label: str, issues: list[ValidationIssue]) -> None:
        self.workspace_label = workspace_label
        self.issues = list(issues)
        super().__init__(self.format_report())

    def format_report(self) -> str:
        lines = [
            "=" * 80,
            f"[CONFIGURATION ERROR] {len(self.issues)} validation issue(s) found in workspace: {self.workspace_label}",
            "=" * 80,
            "",
        ]
        for idx, issue in enumerate(self.issues, start=1):
            lines.append(f"  {idx}. {issue.category}")
            lines.append(f"     Location   : {issue.location}")
            if issue.field:
                lines.append(f"     Field      : {issue.field}")
            lines.append(f"     Problem    : {issue.problem}")
            lines.append(f"     How to fix : {issue.how_to_fix}")
            lines.append("")
        lines.append("=" * 80)
        lines.append(
            "Execution aborted safely (0 state changes written). "
            "Run 'rollback-control validate-config' after fixing."
        )
        lines.append("=" * 80)
        return "\n".join(lines)


# =============================================================================
# TYPED RUNTIME CONFIGURATION MODELS
# =============================================================================
@dataclass(frozen=True)
class RuntimePaths:
    configs_dir: Path
    policies_dir: Path
    templates_dir: Path
    manifests_dir: Path
    workflows_dir: Path
    output_dir: Path
    db_path: str = ":memory:"
    input_root: Path | None = None


@dataclass(frozen=True)
class EngineSettings:
    strict_manifest_freshness: bool = True
    require_initialized_exposure: bool = True
    max_cache_entries: int = 1024
    max_event_log_entries: int = 2048


@dataclass(frozen=True)
class DefaultActionConfig:
    command: str = "interactive_or_help"
    scenario: str = "S01"
    mode: str = "mock"
    suite: str = "acceptance"


@dataclass(frozen=True)
class RuntimeConfig:
    schema_version: str
    paths: RuntimePaths
    scenario_configs: dict[str, str]
    engine: EngineSettings
    default_action: DefaultActionConfig
    storage: StorageConfig = field(default_factory=StorageConfig)
    runtime_file: Path | None = None
    workspace_root: Path = field(default_factory=lambda: Path.cwd().resolve())


@dataclass(frozen=True)
class RuntimeBundle:
    runtime_config: RuntimeConfig
    source_mode: str  # "bundled_defaults" | "workspace" | "explicit_runtime"
    templates: dict[str, dict[str, Any]]
    manifests: dict[str, dict[str, Any]]
    policies: dict[str, Any]
    workflows: dict[str, dict[str, Any]]
    config_digest: str
    auto_bootstrapped: bool = False

    @property
    def output_dir_str(self) -> str:
        if self.source_mode == "bundled_defaults":
            return "output"
        return str(self.runtime_config.paths.output_dir)

    def format_workspace_banner(self, used: StorageConfig | None = None) -> str:
        """`used` is the database a command really uses, which an option or a variable may have changed."""
        if self.source_mode == "bundled_defaults":
            return (
                "[WORKSPACE] Mode: Bundled Defaults (src/rollback_control/defaults) | "
                f"Output: {self.output_dir_str}"
            )
        rt_disp = str(self.runtime_config.runtime_file or self.runtime_config.workspace_root)
        in_disp = str(
            self.runtime_config.paths.input_root
            or self.runtime_config.paths.configs_dir.parent
        )
        out_disp = str(self.runtime_config.paths.output_dir)
        saved_disp = self.runtime_config.storage.display_summary()
        stor_disp = (used or self.runtime_config.storage).display_summary()
        if stor_disp != saved_disp:
            stor_disp += f" (saved setting not used: {saved_disp})"
        return f"[WORKSPACE] Config: {rt_disp} | Input: {in_disp} | Output: {out_disp} | Storage: {stor_disp}"


@dataclass(frozen=True)
class InitResult:
    workspace_root: Path
    runtime_file: Path
    input_dir: Path
    output_dir: Path
    created_files: list[Path]
    skipped_files: list[Path]
    pointer_runtime_file: Path | None = None


# =============================================================================
# ATOMIC FILE WRITER & PATH HELPERS
# =============================================================================
def _atomic_write_text(target_path: Path, content: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        try:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_bytes(target_path: Path, content: bytes) -> None:
    """Byte-exact atomic replace (used to restore a snapshot without altering BOM or line endings)."""
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, target_path)
    except Exception:
        with contextlib.suppress(OSError):
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
        raise


def _resolve_path(raw_path: str, anchor_dir: Path) -> Path:
    p = Path(raw_path).expanduser()
    return p.resolve() if p.is_absolute() else (anchor_dir / p).resolve()


def _format_rel_or_abs(target: Path, anchor: Path) -> str:
    try:
        rel = target.resolve().relative_to(anchor.resolve())
        rel_posix = rel.as_posix()
        return "." if rel_posix == "." else f"./{rel_posix}"
    except ValueError:
        return target.resolve().as_posix()


def _repair_cmd_hint(input_dir: Path | None, output_dir: Path | None) -> str:
    if input_dir is not None and output_dir is not None:
        return f'rollback-control init --dir "{input_dir}" --out-dir "{output_dir}" --repair'
    return "rollback-control init --repair"


# =============================================================================
# WORKSPACE POINTER PERSISTENCE, SCAFFOLDING & SELF-HEALING (`rollback-control init`)
# =============================================================================
_IGNORABLE_OS_METADATA_FILES = {".ds_store", "thumbs.db", "desktop.ini", ".gitkeep"}


def _is_ignorable_os_metadata_file(name: str) -> bool:
    """Returns True for macOS Finder (`.DS_Store`, AppleDouble `._*`) and Windows Explorer metadata files."""
    lower = name.lower()
    return lower in _IGNORABLE_OS_METADATA_FILES or name.startswith("._")


def _is_writable_workspace_anchor(directory: Path) -> bool:
    """
    Returns False when a binary host folder is read-only or ephemeral (e.g. macOS `/Applications`,
    mounted `.dmg` `/Volumes/...`, macOS Gatekeeper `AppTranslocation`, `/usr/local/bin`, or
    Windows `C:/Program Files`), allowing fallback to a user-writable home directory.
    """
    if "AppTranslocation" in directory.parts:
        return False
    probe = directory
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return os.access(probe, os.W_OK)


def get_workspace_state_candidates() -> list[Path]:
    """
    Returns candidate file paths for persisting the active external workspace pointer
    across launches on Windows, Apple macOS (`~/Library/Application Support`), and Linux.
    """
    env_override = os.environ.get("ROLLBACK_CONTROL_STATE_FILE")
    if env_override is not None:
        cleaned = env_override.strip()
        if cleaned.lower() in ("", "0", "false", "none"):
            return []
        return [Path(cleaned).expanduser().resolve()]

    # Keep in-process unit test suites isolated from any personal developer `.venv` state
    if "unittest" in sys.modules or "pytest" in sys.modules:
        return []

    candidates: list[Path] = []
    if not is_frozen_executable():
        candidates.append(Path(sys.prefix).resolve() / ".rollback_control_workspace.json")

    xdg_home = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if sys.platform == "darwin":
        if xdg_home:
            candidates.append(Path(xdg_home).expanduser().resolve() / "rollback_control" / "active_workspace.json")
        candidates.append(
            (Path.home() / "Library" / "Application Support" / "rollback_control" / "active_workspace.json").resolve()
        )
        candidates.append((Path.home() / ".config" / "rollback_control" / "active_workspace.json").resolve())
    elif os.name == "nt":
        base_cfg = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")).resolve()
        candidates.append(base_cfg / "rollback_control" / "active_workspace.json")
    else:
        base_cfg = Path(xdg_home or (Path.home() / ".config")).expanduser().resolve()
        candidates.append(base_cfg / "rollback_control" / "active_workspace.json")
    return candidates


def resolve_workspace_targets(
    input_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
    runtime_out: str | Path | None = None,
) -> tuple[Path, Path, Path, Path]:
    """
    Deterministically resolves `(workspace_root, resolved_input, resolved_output, runtime_file)`
    for `rollback-control init` across Windows, Apple macOS, and Linux.
    """
    exe_dir = get_binary_host_dir()
    if exe_dir is not None:
        default_anchor = (
            exe_dir
            if _is_writable_workspace_anchor(exe_dir)
            else (Path.home().resolve() / "rollback_control_workspace")
        )
    else:
        default_anchor = Path.cwd().resolve()

    if input_dir is None and output_dir is None:
        workspace_root = default_anchor
        resolved_input = (workspace_root / "input").resolve()
        resolved_output = (workspace_root / "output").resolve()
    else:
        resolved_input = (
            Path(input_dir).expanduser().resolve()
            if input_dir is not None
            else (default_anchor / "input").resolve()
        )
        if output_dir is not None:
            resolved_output = Path(output_dir).expanduser().resolve()
        else:
            resolved_output = (resolved_input.parent / "output").resolve()

        workspace_root = (
            resolved_input.parent if resolved_input.parent == resolved_output.parent else default_anchor
        )

    if runtime_out is not None:
        runtime_file = Path(runtime_out).expanduser().resolve()
    else:
        runtime_file = (workspace_root / "runtime.json").resolve()

    return workspace_root, resolved_input, resolved_output, runtime_file


def workspace_has_existing_artifacts(
    resolved_input: Path,
    resolved_output: Path,
    runtime_file: Path,
) -> bool:
    """
    Returns True if `runtime.json` already exists or either `input/` or `output/`
    contains non-metadata files/subdirectories (ignoring `.DS_Store` / `._*` / `Thumbs.db`).
    """
    if runtime_file.exists():
        return True
    if resolved_input.is_dir() and any(
        not _is_ignorable_os_metadata_file(p.name) for p in resolved_input.iterdir()
    ):
        return True
    return bool(
        resolved_output.is_dir()
        and any(not _is_ignorable_os_metadata_file(p.name) for p in resolved_output.iterdir())
    )


def _is_safe_managed_dir(target: Path) -> bool:
    """
    Prevents accidental recursive deletion of filesystem roots, user home,
    package source directories, or standalone executable host folders.
    """
    resolved = target.resolve()
    if resolved.parent == resolved:
        return False
    try:
        if resolved == Path.home().resolve():
            return False
    except RuntimeError:
        pass
    pkg_file = Path(__file__).resolve()
    if resolved == pkg_file.parent or resolved in pkg_file.parents:
        return False
    exe_dir = get_binary_host_dir()
    return not (exe_dir is not None and (resolved == exe_dir or resolved in exe_dir.parents))


def _clean_existing_workspace_artifacts(
    resolved_input: Path,
    resolved_output: Path,
    runtime_file: Path,
) -> None:
    """Deletes existing `input/`, `output/`, and `runtime.json` prior to recreating defaults."""
    if runtime_file.is_file():
        runtime_file.unlink()

    if resolved_input.is_dir():
        if (
            _is_safe_managed_dir(resolved_input)
            and resolved_input != resolved_output
            and resolved_input not in resolved_output.parents
        ):
            shutil.rmtree(resolved_input)
        else:
            for subdir in {s for s, _ in DEFAULT_INPUT_FILES}:
                sub_path = resolved_input / subdir
                if sub_path.is_dir() and _is_safe_managed_dir(sub_path):
                    shutil.rmtree(sub_path)

    if (
        resolved_output.is_dir()
        and _is_safe_managed_dir(resolved_output)
        and resolved_output != resolved_input
        and resolved_output not in resolved_input.parents
    ):
        shutil.rmtree(resolved_output)


def record_active_workspace_pointer(
    runtime_file: Path,
    *,
    resolved_input: Path | None = None,
    resolved_output: Path | None = None,
    write_exe_pointer: bool | None = None,
) -> Path | None:
    """
    Persists the active workspace pointer so future launches reuse the same external
    `input/` and `output/` directories without overwriting manual user edits:
    - Standalone binary mode: writes `<exe_dir>/runtime.json` pointer when workspace differs from `exe_dir`.
    - Python CLI mode: writes `.rollback_control_workspace.json` in `sys.prefix` (or user config dir fallback).
    """
    rt_resolved = runtime_file.resolve()
    exe_dir = get_binary_host_dir()
    should_write_exe = is_frozen_executable() if write_exe_pointer is None else write_exe_pointer
    pointer_file: Path | None = None

    if (
        should_write_exe
        and exe_dir is not None
        and exe_dir.resolve() != rt_resolved.parent
        and _is_writable_workspace_anchor(exe_dir)
    ):
        default_rt = load_bundled_json("runtime.json", strip_meta=False)
        in_base = resolved_input if resolved_input is not None else (rt_resolved.parent / "input").resolve()
        out_base = resolved_output if resolved_output is not None else (rt_resolved.parent / "output").resolve()
        candidate_ptr = (exe_dir / "runtime.json").resolve()
        ptr_storage = _build_storage_json_block(
            {
                **{k: v for k, v in (default_rt.get("storage") or {}).items() if not str(k).startswith("_")},
                "sqlite_file": (out_base / "rollback_control.db").as_posix(),
            }
        )
        ptr_obj: dict[str, Any] = {
            "_description": (
                "Active workspace pointer generated by 'rollback-control init'. "
                "Directs standalone executable runs to the configured organization workspace."
            ),
            "schema_version": str(default_rt.get("schema_version", "1.1")),
            "active_workspace_runtime": rt_resolved.as_posix(),
            "paths": {
                "configs_dir": (in_base / "configs").as_posix(),
                "policies_dir": (in_base / "policies").as_posix(),
                "templates_dir": (in_base / "templates").as_posix(),
                "manifests_dir": (in_base / "manifests").as_posix(),
                "workflows_dir": (in_base / "workflows").as_posix(),
                "output_dir": out_base.as_posix(),
                "db_path": ":memory:",
            },
            "storage": ptr_storage,
            "scenario_configs": dict(default_rt.get("scenario_configs", {})),
            "engine": dict(default_rt.get("engine", {})),
            "default_action": dict(default_rt.get("default_action", {})),
        }
        try:
            _atomic_write_text(candidate_ptr, json.dumps(ptr_obj, indent=2) + "\n")
            pointer_file = candidate_ptr
        except OSError:
            pointer_file = None

    needs_user_state_ptr = (not is_frozen_executable() and write_exe_pointer is not False) or (
        is_frozen_executable()
        and pointer_file is None
        and exe_dir is not None
        and exe_dir.resolve() != rt_resolved.parent
    )
    if needs_user_state_ptr:
        state_payload = (
            json.dumps(
                {
                    "_description": "Active workspace pointer tracked by rollback_control.",
                    "schema_version": "1.0",
                    "active_workspace_runtime": rt_resolved.as_posix(),
                },
                indent=2,
            )
            + "\n"
        )
        for state_candidate in get_workspace_state_candidates():
            try:
                _atomic_write_text(state_candidate, state_payload)
                if pointer_file is None:
                    pointer_file = state_candidate
                break
            except OSError:
                continue

    return pointer_file


def _default_runtime_object(input_dirs: dict[str, Path], output_dir: Path, anchor: Path) -> dict[str, Any]:
    """The default workspace `runtime.json` content, with folders written relative to `anchor` where possible."""
    default_rt = load_bundled_json("runtime.json", strip_meta=False)
    storage = {k: v for k, v in (default_rt.get("storage") or {}).items() if not str(k).startswith("_")}
    storage["sqlite_file"] = _format_rel_or_abs(output_dir / "rollback_control.db", anchor)
    return {
        "_description": (
            "Organization runtime configuration for rollback_control. "
            "Relative paths resolve against the directory containing this runtime.json file."
        ),
        "schema_version": str(default_rt.get("schema_version", "1.1")),
        "paths": {
            **{key: _format_rel_or_abs(path, anchor) for key, path in input_dirs.items()},
            "output_dir": _format_rel_or_abs(output_dir, anchor),
            "db_path": ":memory:",
        },
        "storage": _build_storage_json_block(storage),
        "scenario_configs": dict(default_rt.get("scenario_configs", {})),
        "engine": dict(default_rt.get("engine", {})),
        "default_action": dict(default_rt.get("default_action", {})),
    }


def initialize_workspace(
    input_dir: str | Path | None = None,
    output_dir: str | Path | None = None,
    runtime_out: str | Path | None = None,
    *,
    repair: bool = False,
    force: bool = False,
    clean_reset: bool = False,
    write_exe_pointer: bool | None = None,
) -> InitResult:
    """
    Scaffolds, repairs, or resets an external user workspace containing `runtime.json`,
    all 5 `input/` subdirectories populated from `rollback_control.defaults`,
    and the `output/` directory.
    """
    workspace_root, resolved_input, resolved_output, runtime_file = resolve_workspace_targets(
        input_dir=input_dir,
        output_dir=output_dir,
        runtime_out=runtime_out,
    )
    path_anchor = runtime_file.parent

    if (clean_reset or force) and not repair:
        _clean_existing_workspace_artifacts(resolved_input, resolved_output, runtime_file)

    created: list[Path] = []
    skipped: list[Path] = []

    # 1. Create output directory
    resolved_output.mkdir(parents=True, exist_ok=True)

    # 2. Export all canonical default JSON files into `<resolved_input>/<subdir>/<filename>`
    overwrite_files = force or clean_reset
    for subdir, filename in DEFAULT_INPUT_FILES:
        dest = resolved_input / subdir / filename
        if dest.is_file() and not overwrite_files:
            skipped.append(dest)
            continue
        raw_text = read_bundled_text(subdir, filename)
        _atomic_write_text(dest, raw_text if raw_text.endswith("\n") else raw_text + "\n")
        created.append(dest)

    # 3. Build and write workspace `runtime.json` (skip in --repair mode if already present unless reset/force)
    input_dirs = {f"{name}_dir": resolved_input / name for name in _INPUT_SUBDIRS}
    workspace_rt_obj = _default_runtime_object(input_dirs, resolved_output, path_anchor)

    if not runtime_file.is_file() or overwrite_files or not repair:
        write_runtime_settings(runtime_file, workspace_rt_obj)
        created.append(runtime_file)
    else:
        skipped.append(runtime_file)

    # 4. Persist active workspace pointer so future sessions automatically reuse this workspace
    pointer_file = record_active_workspace_pointer(
        runtime_file,
        resolved_input=resolved_input,
        resolved_output=resolved_output,
        write_exe_pointer=write_exe_pointer,
    )

    return InitResult(
        workspace_root=workspace_root,
        runtime_file=runtime_file,
        input_dir=resolved_input,
        output_dir=resolved_output,
        created_files=created,
        skipped_files=skipped,
        pointer_runtime_file=pointer_file,
    )


# =============================================================================
# 4-LAYER WORKSPACE & BUNDLE VALIDATOR
# =============================================================================
def _scan_for_secret_literals(
    obj: Any,
    location: str,
    issues: list[ValidationIssue],
    prefix: str = "",
) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).startswith("_"):
                continue
            field_path = f"{prefix}.{k}" if prefix else str(k)
            lower_k = str(k).lower()
            if (
                any(tok in lower_k for tok in _FORBIDDEN_SECRET_KEY_SUBSTRINGS)
                and not lower_k.endswith(("_env", "_ref", "_id", "_ids", "_topic"))
                and isinstance(v, str)
                and v.strip()
            ):
                issues.append(
                    ValidationIssue(
                        category="SECURITY_VIOLATION_SECRET_IN_CONFIG",
                        location=location,
                        field=field_path,
                        problem="Plaintext secret or credential field detected inside JSON configuration.",
                        how_to_fix=(
                            "Never store raw secrets, API keys, or passwords in JSON files. "
                            "Remove this field and pass credentials via environment variables."
                        ),
                    )
                )
            _scan_for_secret_literals(v, location, issues, field_path)
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _scan_for_secret_literals(item, location, issues, f"{prefix}[{idx}]")


def _read_and_parse_json_object(
    file_path: Path,
    issues: list[ValidationIssue],
) -> dict[str, Any] | None:
    try:
        raw_text = file_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        issues.append(
            ValidationIssue(
                category="FILE_READ_ERROR",
                location=str(file_path),
                problem=f"Could not read configuration file: {exc}",
                how_to_fix="Check file permissions and ensure the file is readable UTF-8 JSON.",
            )
        )
        return None

    try:
        parsed = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        issues.append(
            ValidationIssue(
                category="INVALID_JSON_SYNTAX",
                location=f"{file_path} (line {exc.lineno}, column {exc.colno})",
                problem=f"Malformed JSON syntax: {exc.msg}",
                how_to_fix=(
                    f"Open '{file_path.name}' at line {exc.lineno}, column {exc.colno} and fix "
                    "missing/trailing commas, unquoted keys, or unclosed brackets."
                ),
            )
        )
        return None

    if not isinstance(parsed, dict):
        issues.append(
            ValidationIssue(
                category="INVALID_JSON_ROOT",
                location=str(file_path),
                problem=f"Top-level JSON value must be an object ({{...}}), got {type(parsed).__name__}.",
                how_to_fix=f"Ensure '{file_path.name}' starts with '{{' and ends with '}}'.",
            )
        )
        return None

    _scan_for_secret_literals(parsed, str(file_path), issues)
    return {k: v for k, v in parsed.items() if not k.startswith("_")}


def validate_template_definition(
    template_id: str,
    spec: Any,
    location: str,
    issues: list[ValidationIssue],
) -> bool:
    """Layer 3 & Layer 4 validation for an organization notification template."""
    before = len(issues)
    if not SAFE_IDENTIFIER_PATTERN.match(template_id):
        issues.append(
            ValidationIssue(
                category="INVALID_TEMPLATE_ID",
                location=location,
                field=template_id,
                problem=f"Template ID '{template_id}' contains illegal characters.",
                how_to_fix=f"Use only letters, digits, and '_.:@-' (1-64 chars) matching {SAFE_IDENTIFIER_PATTERN.pattern}.",
            )
        )
    if not isinstance(spec, dict):
        issues.append(
            ValidationIssue(
                category="INVALID_TEMPLATE_SCHEMA",
                location=location,
                field=template_id,
                problem=f"Template definition must be a JSON object, got {type(spec).__name__}.",
                how_to_fix="Define 'version', 'is_completion_template', 'required_fields', 'allowed_status', and 'render_format'.",
            )
        )
        return False

    allowed_keys = {
        "version",
        "is_completion_template",
        "required_fields",
        "optional_fields",
        "allowed_status",
        "render_format",
        "description",
    }
    clean_spec = {k: v for k, v in spec.items() if not k.startswith("_")}
    unknown = set(clean_spec.keys()) - allowed_keys
    if unknown:
        issues.append(
            ValidationIssue(
                category="UNKNOWN_TEMPLATE_FIELD",
                location=location,
                field=f"{template_id}.{sorted(unknown)[0]}",
                problem=f"Unrecognized template field(s): {sorted(unknown)}.",
                how_to_fix=f"Remove unknown fields. Allowed fields: {sorted(allowed_keys)}.",
            )
        )

    version = clean_spec.get("version")
    if not isinstance(version, str) or not version.strip():
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field=f"{template_id}.version",
                problem="'version' must be a non-empty string (e.g. '1.0').",
                how_to_fix=f"Set '\"version\": \"1.0\"' under '{template_id}'.",
            )
        )

    is_comp = clean_spec.get("is_completion_template")
    if not isinstance(is_comp, bool):
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field=f"{template_id}.is_completion_template",
                problem="'is_completion_template' must be a boolean (true or false).",
                how_to_fix="Set '\"is_completion_template\": false' (for pending notices) or 'true' (for completion notices).",
            )
        )

    req_fields = clean_spec.get("required_fields")
    opt_fields = clean_spec.get("optional_fields", [])
    if not isinstance(req_fields, list) or not req_fields or not all(isinstance(x, str) and x.strip() for x in req_fields):
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field=f"{template_id}.required_fields",
                problem="'required_fields' must be a non-empty list of field name strings.",
                how_to_fix="Provide at least one required field name, e.g. [\"payment_id\", \"status\"].",
            )
        )
        req_set: set[str] = set()
    else:
        req_set = set(req_fields)

    if not isinstance(opt_fields, list) or not all(isinstance(x, str) and x.strip() for x in opt_fields):
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field=f"{template_id}.optional_fields",
                problem="'optional_fields' must be a list of strings.",
                how_to_fix="Set 'optional_fields' to a JSON array of string field names (or []).",
            )
        )
        opt_set: set[str] = set()
    else:
        opt_set = set(opt_fields)

    allowed_statuses = clean_spec.get("allowed_status")
    if (
        not isinstance(allowed_statuses, list)
        or not allowed_statuses
        or not all(isinstance(s, str) and s.strip() for s in allowed_statuses)
    ):
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field=f"{template_id}.allowed_status",
                problem="'allowed_status' must be a non-empty list of permitted status strings.",
                how_to_fix="Specify permitted status values, e.g. [\"INVESTIGATION_PENDING\"].",
            )
        )
        status_list: list[str] = []
    else:
        status_list = list(allowed_statuses)

    render_fmt = clean_spec.get("render_format")
    if not isinstance(render_fmt, str) or not render_fmt.strip():
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field=f"{template_id}.render_format",
                problem="'render_format' must be a non-empty format string.",
                how_to_fix="Provide a message format string using {field_name} placeholders.",
            )
        )
    else:
        try:
            declared_slots = req_set | opt_set
            for _lit, field_name, _fmt_spec, _conv in _FORMATTER.parse(render_fmt):
                if field_name is None:
                    continue
                if "." in field_name or "[" in field_name or not field_name.strip():
                    issues.append(
                        ValidationIssue(
                            category="UNSAFE_TEMPLATE_PLACEHOLDER",
                            location=location,
                            field=f"{template_id}.render_format",
                            problem=f"Placeholder '{{{field_name}}}' uses attribute/index traversal or is empty.",
                            how_to_fix="Use simple field names like '{payment_id}' without '.' or '['.",
                        )
                    )
                elif declared_slots and field_name not in declared_slots:
                    issues.append(
                        ValidationIssue(
                            category="UNDECLARED_TEMPLATE_PLACEHOLDER",
                            location=location,
                            field=f"{template_id}.render_format",
                            problem=(
                                f"Placeholder '{{{field_name}}}' in 'render_format' is not listed in "
                                f"'required_fields' or 'optional_fields' ({sorted(declared_slots)})."
                            ),
                            how_to_fix=f"Add '{field_name}' to 'required_fields' or 'optional_fields', or fix the placeholder typo.",
                        )
                    )
        except ValueError as exc:
            issues.append(
                ValidationIssue(
                    category="MALFORMED_RENDER_FORMAT",
                    location=location,
                    field=f"{template_id}.render_format",
                    problem=f"Invalid brace syntax in 'render_format': {exc}",
                    how_to_fix="Ensure every '{' has a matching '}' in 'render_format'.",
                )
            )

        # Layer 4 Anti-Smuggling Check: non-completion templates MUST NOT assert completion!
        if is_comp is False:
            # Strip placeholders before checking literal text so field names like {dispute_id} don't false-match
            literal_only = "".join(lit for lit, _fn, _fs, _cv in _FORMATTER.parse(render_fmt) if lit)
            match = FORBIDDEN_COMPLETION_PATTERNS.search(literal_only)
            if match:
                issues.append(
                    ValidationIssue(
                        category="TEMPLATE_COMPLETION_SMUGGLING",
                        location=location,
                        field=f"{template_id}.render_format",
                        problem=(
                            f"Template has 'is_completion_template: false', but its text contains "
                            f"forbidden completion wording ({match.group(0)!r})."
                        ),
                        how_to_fix=(
                            "Remove completion wording ('completed', 'resolved', 'settled', 'done', etc.) "
                            "from this pending status template, or set 'is_completion_template: true'."
                        ),
                    )
                )
            for st in status_list:
                st_match = FORBIDDEN_COMPLETION_PATTERNS.search(st)
                if st_match:
                    issues.append(
                        ValidationIssue(
                            category="TEMPLATE_COMPLETION_SMUGGLING",
                            location=location,
                            field=f"{template_id}.allowed_status",
                            problem=(
                                f"Pending template ('is_completion_template: false') permits completion-like "
                                f"status code '{st}'."
                            ),
                            how_to_fix="Use a pending status code (e.g. 'INVESTIGATION_PENDING') for non-completion templates.",
                        )
                    )

    return len(issues) == before


def _validate_manifest_definition(
    manifest_key: str,
    spec: Any,
    location: str,
    issues: list[ValidationIssue],
) -> None:
    if not isinstance(spec, dict):
        issues.append(
            ValidationIssue(
                category="INVALID_MANIFEST_SCHEMA",
                location=location,
                field=manifest_key,
                problem=f"Manifest '{manifest_key}' must be a JSON object, got {type(spec).__name__}.",
                how_to_fix="Provide a valid provider capability manifest object.",
            )
        )
        return

    required_str_fields = ("participant_id", "api_version", "operation_version", "effect_type", "evidence_authority")
    for rf in required_str_fields:
        val = spec.get(rf)
        if not isinstance(val, str) or not val.strip():
            issues.append(
                ValidationIssue(
                    category="MISSING_OR_INVALID_FIELD",
                    location=location,
                    field=f"{manifest_key}.{rf}",
                    problem=f"Manifest '{manifest_key}' is missing required non-empty string field '{rf}'.",
                    how_to_fix=f"Add a non-empty string value for '{rf}' in '{manifest_key}'.",
                )
            )

    for lf in ("supported_verifiers", "supported_operations", "registered_keys"):
        lval = spec.get(lf)
        if not isinstance(lval, list) or not lval or not all(isinstance(x, str) and x.strip() for x in lval):
            issues.append(
                ValidationIssue(
                    category="MISSING_OR_INVALID_FIELD",
                    location=location,
                    field=f"{manifest_key}.{lf}",
                    problem=f"'{lf}' must be a non-empty list of strings.",
                    how_to_fix=f"Provide at least one entry in '{manifest_key}.{lf}'.",
                )
            )

    caps = spec.get("capabilities")
    if not isinstance(caps, dict) or not isinstance(caps.get("validity_mode"), str):
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field=f"{manifest_key}.capabilities.validity_mode",
                problem="Manifest must declare 'capabilities.validity_mode' ('PARTICIPANT_GUARDED', 'DISPATCH_GUARDED', or 'SNAPSHOT_ONLY').",
                how_to_fix=f"Set 'capabilities.validity_mode' in '{manifest_key}'.",
            )
        )

    fresh = spec.get("freshness_condition")
    if not isinstance(fresh, dict) or isinstance(fresh.get("max_age_sec"), bool) or not isinstance(fresh.get("max_age_sec"), int) or fresh["max_age_sec"] <= 0:
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field=f"{manifest_key}.freshness_condition.max_age_sec",
                problem="'freshness_condition.max_age_sec' must be a positive integer.",
                how_to_fix=f"Set a positive integer 'max_age_sec' (e.g. 300) in '{manifest_key}.freshness_condition'.",
            )
        )

    tp_raw = spec.get("transport_policy")
    if tp_raw is not None:
        if not isinstance(tp_raw, dict):
            issues.append(
                ValidationIssue(
                    category="INVALID_TRANSPORT_POLICY",
                    location=location,
                    field=f"{manifest_key}.transport_policy",
                    problem="'transport_policy' must be a JSON object.",
                    how_to_fix="Provide timeout_sec, require_tls, allow_implicit_retries, allow_redirects.",
                )
            )
        else:
            try:
                tp = TransportPolicy(
                    timeout_sec=tp_raw.get("timeout_sec", 10.0),
                    require_tls=bool(tp_raw.get("require_tls", True)),
                    allow_implicit_retries=bool(tp_raw.get("allow_implicit_retries", False)),
                    allow_redirects=bool(tp_raw.get("allow_redirects", False)),
                )
                ok, reason = tp.validate_for_manifest(spec)
                if not ok:
                    issues.append(
                        ValidationIssue(
                            category="UNSAFE_TRANSPORT_POLICY",
                            location=location,
                            field=f"{manifest_key}.transport_policy",
                            problem=f"Transport policy violates provider capability safety contract: {reason}.",
                            how_to_fix="Set 'allow_implicit_retries: false' and 'allow_redirects: false' for single-attempt providers.",
                        )
                    )
            except (TypeError, ValueError) as exc:
                issues.append(
                    ValidationIssue(
                        category="INVALID_TRANSPORT_POLICY",
                        location=location,
                        field=f"{manifest_key}.transport_policy",
                        problem=str(exc),
                        how_to_fix="Ensure 'timeout_sec' is a positive number.",
                    )
                )


def _validate_policy_object(
    policy_obj: dict[str, Any],
    location: str,
    templates: dict[str, dict[str, Any]],
    participant_index: dict[str, dict[str, Any]],
    issues: list[ValidationIssue],
) -> None:
    allowed_top = {"policy_id", "policy_revision", "scenarios"}
    unknown_top = set(policy_obj.keys()) - allowed_top
    if unknown_top:
        issues.append(
            ValidationIssue(
                category="UNKNOWN_POLICY_FIELD",
                location=location,
                field=sorted(unknown_top)[0],
                problem=f"Unrecognized top-level policy field(s): {sorted(unknown_top)}.",
                how_to_fix=f"Allowed policy fields are: {sorted(allowed_top)}.",
            )
        )

    pol_rev = policy_obj.get("policy_revision")
    if isinstance(pol_rev, bool) or not isinstance(pol_rev, int) or pol_rev < 1:
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field="policy_revision",
                problem="'policy_revision' must be an integer >= 1.",
                how_to_fix="Set '\"policy_revision\": 1' (or higher integer) in your policy JSON.",
            )
        )

    scenarios = policy_obj.get("scenarios")
    if not isinstance(scenarios, dict) or not scenarios:
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field="scenarios",
                problem="Policy file must define a non-empty 'scenarios' object (S01, S02, S14, S24).",
                how_to_fix="Restore the 'scenarios' block or run 'rollback-control init --repair'.",
            )
        )
        return

    req_scen_keys = {
        "alternative_id",
        "repair_route",
        "repair_participant_id",
        "verifier_id",
        "expected_authority",
        "allowed_work_item_statuses",
        "residual_obligation_rule",
        "pending_template_id",
        "pending_status_code",
        "completion_template_id",
        "completion_status_code",
    }
    for scen_name, s_pol in scenarios.items():
        if not isinstance(s_pol, dict):
            issues.append(
                ValidationIssue(
                    category="INVALID_POLICY_SCENARIO",
                    location=location,
                    field=f"scenarios.{scen_name}",
                    problem="Scenario policy entry must be a JSON object.",
                    how_to_fix=f"Ensure 'scenarios.{scen_name}' is a JSON object.",
                )
            )
            continue
        clean_sp = {k: v for k, v in s_pol.items() if not k.startswith("_")}
        missing = req_scen_keys - set(clean_sp.keys())
        if missing:
            issues.append(
                ValidationIssue(
                    category="MISSING_POLICY_FIELD",
                    location=location,
                    field=f"scenarios.{scen_name}",
                    problem=f"Missing required policy field(s): {sorted(missing)}.",
                    how_to_fix=f"Add {sorted(missing)} to 'scenarios.{scen_name}'.",
                )
            )
            continue
        extra = set(clean_sp.keys()) - req_scen_keys
        if extra:
            issues.append(
                ValidationIssue(
                    category="UNKNOWN_POLICY_FIELD",
                    location=location,
                    field=f"scenarios.{scen_name}.{sorted(extra)[0]}",
                    problem=f"Unknown scenario policy field(s): {sorted(extra)}.",
                    how_to_fix=f"Remove unknown fields. Allowed: {sorted(req_scen_keys)}.",
                )
            )

        res_rule = clean_sp.get("residual_obligation_rule")
        if res_rule not in _VALID_RESIDUAL_RULES:
            issues.append(
                ValidationIssue(
                    category="INVALID_POLICY_VALUE",
                    location=location,
                    field=f"scenarios.{scen_name}.residual_obligation_rule",
                    problem=f"Invalid residual_obligation_rule {res_rule!r}.",
                    how_to_fix=f"Use one of {sorted(_VALID_RESIDUAL_RULES)} so original obligations remain retained.",
                )
            )

        statuses = clean_sp.get("allowed_work_item_statuses")
        if not isinstance(statuses, list) or not statuses or not all(isinstance(s, str) and s.strip() for s in statuses):
            issues.append(
                ValidationIssue(
                    category="INVALID_POLICY_VALUE",
                    location=location,
                    field=f"scenarios.{scen_name}.allowed_work_item_statuses",
                    problem="'allowed_work_item_statuses' must be a non-empty list of strings.",
                    how_to_fix="Set e.g. [\"OPEN\", \"ACCEPTED\"].",
                )
            )

        # Cross-file check: repair_participant_id & verifier_id in manifests
        rep_pid = str(clean_sp["repair_participant_id"])
        ver_id = str(clean_sp["verifier_id"])
        if rep_pid not in participant_index:
            issues.append(
                ValidationIssue(
                    category="UNREGISTERED_PARTICIPANT_REFERENCE",
                    location=location,
                    field=f"scenarios.{scen_name}.repair_participant_id",
                    problem=f"Participant '{rep_pid}' is not declared in manifests.",
                    how_to_fix=f"Use a registered participant_id ({sorted(participant_index.keys())}) or add '{rep_pid}' to manifests.",
                )
            )
        else:
            m = participant_index[rep_pid]
            if ver_id not in m.get("supported_verifiers", []):
                issues.append(
                    ValidationIssue(
                        category="UNSUPPORTED_VERIFIER_REFERENCE",
                        location=location,
                        field=f"scenarios.{scen_name}.verifier_id",
                        problem=f"Verifier '{ver_id}' is not supported by participant '{rep_pid}'.",
                        how_to_fix=f"Use one of {m.get('supported_verifiers', [])} or update '{rep_pid}' in manifests.",
                    )
                )

        # Cross-file check: pending_template_id & completion_template_id in templates
        pend_tpl = str(clean_sp["pending_template_id"])
        pend_st = str(clean_sp["pending_status_code"])
        if pend_tpl not in templates:
            issues.append(
                ValidationIssue(
                    category="UNKNOWN_TEMPLATE_REFERENCE",
                    location=location,
                    field=f"scenarios.{scen_name}.pending_template_id",
                    problem=f"Pending template '{pend_tpl}' does not exist in templates.",
                    how_to_fix=f"Define '{pend_tpl}' in approved_templates.json or choose from {sorted(templates.keys())}.",
                )
            )
        else:
            tspec = templates[pend_tpl]
            if tspec.get("is_completion_template", False):
                issues.append(
                    ValidationIssue(
                        category="POLICY_SAFETY_VIOLATION",
                        location=location,
                        field=f"scenarios.{scen_name}.pending_template_id",
                        problem=f"Pending status policy cannot reference completion template '{pend_tpl}'.",
                        how_to_fix="Choose a template with 'is_completion_template: false' for pending status notices.",
                    )
                )
            if pend_st not in tspec.get("allowed_status", []):
                issues.append(
                    ValidationIssue(
                        category="TEMPLATE_STATUS_MISMATCH",
                        location=location,
                        field=f"scenarios.{scen_name}.pending_status_code",
                        problem=f"Status '{pend_st}' is not in '{pend_tpl}.allowed_status' ({tspec.get('allowed_status')}).",
                        how_to_fix=f"Set 'pending_status_code' to one of {tspec.get('allowed_status')} or add '{pend_st}' to '{pend_tpl}.allowed_status'.",
                    )
                )

        comp_tpl = str(clean_sp["completion_template_id"])
        comp_st = str(clean_sp["completion_status_code"])
        if comp_tpl not in templates:
            issues.append(
                ValidationIssue(
                    category="UNKNOWN_TEMPLATE_REFERENCE",
                    location=location,
                    field=f"scenarios.{scen_name}.completion_template_id",
                    problem=f"Completion template '{comp_tpl}' does not exist in templates.",
                    how_to_fix=f"Define '{comp_tpl}' in approved_templates.json or choose from {sorted(templates.keys())}.",
                )
            )
        else:
            cspec = templates[comp_tpl]
            if not cspec.get("is_completion_template", False):
                issues.append(
                    ValidationIssue(
                        category="POLICY_SAFETY_VIOLATION",
                        location=location,
                        field=f"scenarios.{scen_name}.completion_template_id",
                        problem=f"Completion policy must reference a template with 'is_completion_template: true' (got '{comp_tpl}').",
                        how_to_fix="Choose a template with 'is_completion_template: true' for final completion notices.",
                    )
                )
            if comp_st not in cspec.get("allowed_status", []):
                issues.append(
                    ValidationIssue(
                        category="TEMPLATE_STATUS_MISMATCH",
                        location=location,
                        field=f"scenarios.{scen_name}.completion_status_code",
                        problem=f"Status '{comp_st}' is not in '{comp_tpl}.allowed_status' ({cspec.get('allowed_status')}).",
                        how_to_fix=f"Set 'completion_status_code' to one of {cspec.get('allowed_status')}.",
                    )
                )


def _validate_workflow_object(
    wf_obj: dict[str, Any],
    location: str,
    templates: dict[str, dict[str, Any]],
    participant_index: dict[str, dict[str, Any]],
    issues: list[ValidationIssue],
) -> str | None:
    wf_id = wf_obj.get("workflow_id")
    if not isinstance(wf_id, str) or not wf_id.strip():
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field="workflow_id",
                problem="Workflow file must declare a non-empty string 'workflow_id'.",
                how_to_fix="Add e.g. '\"workflow_id\": \"S01\"' (or your custom workflow ID).",
            )
        )
        return None

    for rev_field in ("graph_revision", "manifest_revision"):
        rval = wf_obj.get(rev_field, 1)
        if isinstance(rval, bool) or not isinstance(rval, int) or rval < 1:
            issues.append(
                ValidationIssue(
                    category="MISSING_OR_INVALID_FIELD",
                    location=location,
                    field=rev_field,
                    problem=f"'{rev_field}' must be an integer >= 1.",
                    how_to_fix=f"Set '\"{rev_field}\": 1' in '{Path(location).name}'.",
                )
            )

    pred = wf_obj.get("predecessor")
    if not isinstance(pred, dict):
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field="predecessor",
                problem="Workflow must define a 'predecessor' obligation object.",
                how_to_fix="Define 'predecessor' with 'obligation_id', 'participant_id', 'predicate_id', and 'verifier_id'.",
            )
        )
    else:
        missing_pred_keys = [
            pk
            for pk in ("obligation_id", "participant_id", "predicate_id", "verifier_id")
            if not isinstance(pred.get(pk), str) or not str(pred.get(pk)).strip()
        ]
        issues.extend(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field=f"predecessor.{pk}",
                problem=f"Predecessor is missing required string field '{pk}'.",
                how_to_fix=f"Set 'predecessor.{pk}' in '{Path(location).name}'.",
            )
            for pk in missing_pred_keys
        )
        p_pid = pred.get("participant_id")
        p_vid = pred.get("verifier_id")
        if isinstance(p_pid, str) and p_pid in participant_index:
            m = participant_index[p_pid]
            if isinstance(p_vid, str) and p_vid not in m.get("supported_verifiers", []):
                issues.append(
                    ValidationIssue(
                        category="UNSUPPORTED_VERIFIER_REFERENCE",
                        location=location,
                        field="predecessor.verifier_id",
                        problem=f"Verifier '{p_vid}' is not supported by predecessor participant '{p_pid}'.",
                        how_to_fix=f"Use one of {m.get('supported_verifiers', [])}.",
                    )
                )
        elif isinstance(p_pid, str) and p_pid.strip():
            issues.append(
                ValidationIssue(
                    category="UNREGISTERED_PARTICIPANT_REFERENCE",
                    location=location,
                    field="predecessor.participant_id",
                    problem=f"Predecessor participant '{p_pid}' is not declared in manifests.",
                    how_to_fix=f"Choose from {sorted(participant_index.keys())} or add '{p_pid}' to manifests.",
                )
            )

    succs = wf_obj.get("successors")
    if not isinstance(succs, list) or not succs:
        issues.append(
            ValidationIssue(
                category="MISSING_OR_INVALID_FIELD",
                location=location,
                field="successors",
                problem="Workflow must define a non-empty 'successors' list.",
                how_to_fix="Provide at least one successor step in 'successors'.",
            )
        )
    else:
        seen_succ_ids: set[str] = set()
        for idx, succ in enumerate(succs):
            if not isinstance(succ, dict):
                issues.append(
                    ValidationIssue(
                        category="INVALID_SUCCESSOR_SCHEMA",
                        location=location,
                        field=f"successors[{idx}]",
                        problem="Each successor entry must be a JSON object.",
                        how_to_fix=f"Fix 'successors[{idx}]' in '{Path(location).name}'.",
                    )
                )
                continue
            sid = succ.get("successor_id")
            if not isinstance(sid, str) or not sid.strip():
                issues.append(
                    ValidationIssue(
                        category="MISSING_OR_INVALID_FIELD",
                        location=location,
                        field=f"successors[{idx}].successor_id",
                        problem="Each successor must define a unique 'successor_id'.",
                        how_to_fix=f"Set 'successor_id' on 'successors[{idx}]'.",
                    )
                )
            elif sid in seen_succ_ids:
                issues.append(
                    ValidationIssue(
                        category="DUPLICATE_SUCCESSOR_ID",
                        location=location,
                        field=f"successors[{idx}].successor_id",
                        problem=f"Duplicate successor_id '{sid}' in workflow.",
                        how_to_fix="Give each successor a distinct 'successor_id'.",
                    )
                )
            else:
                seen_succ_ids.add(sid)

            spid = succ.get("participant_id")
            vmode = succ.get("validity_mode", "DISPATCH_GUARDED")
            if not isinstance(spid, str) or spid not in participant_index:
                issues.append(
                    ValidationIssue(
                        category="UNREGISTERED_PARTICIPANT_REFERENCE",
                        location=location,
                        field=f"successors[{idx}].participant_id",
                        problem=f"Successor participant '{spid}' is not declared in manifests.",
                        how_to_fix=f"Use a declared participant_id from {sorted(participant_index.keys())}.",
                    )
                )
            else:
                sm = participant_index[spid]
                sup_modes = sm.get("capabilities", {}).get("supported_validity_modes", [])
                if sup_modes and vmode not in sup_modes:
                    issues.append(
                        ValidationIssue(
                            category="UNSUPPORTED_VALIDITY_MODE",
                            location=location,
                            field=f"successors[{idx}].validity_mode",
                            problem=f"Validity mode '{vmode}' is not supported by '{spid}' (supported: {sup_modes}).",
                            how_to_fix=f"Set 'validity_mode' on '{sid}' to one of {sup_modes}.",
                        )
                    )

            req_tpl = succ.get("required_template_id")
            req_st = succ.get("required_status_code")
            if req_tpl is not None:
                if not isinstance(req_tpl, str) or req_tpl not in templates:
                    issues.append(
                        ValidationIssue(
                            category="UNKNOWN_TEMPLATE_REFERENCE",
                            location=location,
                            field=f"successors[{idx}].required_template_id",
                            problem=f"Successor '{sid}' references unknown template '{req_tpl}'.",
                            how_to_fix=f"Define '{req_tpl}' in templates or choose from {sorted(templates.keys())}.",
                        )
                    )
                elif req_st is not None and req_st not in templates[req_tpl].get("allowed_status", []):
                    issues.append(
                        ValidationIssue(
                            category="TEMPLATE_STATUS_MISMATCH",
                            location=location,
                            field=f"successors[{idx}].required_status_code",
                            problem=(
                                f"Successor '{sid}' requires status '{req_st}', which is not permitted "
                                f"by template '{req_tpl}' ({templates[req_tpl].get('allowed_status')})."
                            ),
                            how_to_fix=f"Set 'required_status_code' to one of {templates[req_tpl].get('allowed_status')}.",
                        )
                    )

    # Layer 4: 3-color DFS DAG cycle check
    if isinstance(pred, dict) and isinstance(succs, list):
        probe_graph = {
            "predecessor": {
                **pred,
                "operation_id": pred.get("operation_id") or pred.get("operation_id_prefix", "op_pred"),
            },
            "successors": [s for s in succs if isinstance(s, dict)],
            "edges": wf_obj.get("edges", []),
        }
        cycle = detect_workflow_graph_cycle(probe_graph)
        if cycle is not None:
            issues.append(
                ValidationIssue(
                    category="WORKFLOW_DAG_CYCLE_DETECTED",
                    location=location,
                    field="edges",
                    problem=f"Unbounded cycle detected in workflow graph: {' -> '.join(cycle)}.",
                    how_to_fix="Remove the cyclic edge, or mark a bounded retry loop with 'bounded: true' and positive 'max_iterations'.",
                )
            )

    # Validate declarative playbook steps if present
    if wf_obj.get("mode") == "playbook" or "execution_steps" in wf_obj:
        steps = wf_obj.get("execution_steps")
        if not isinstance(steps, list) or not steps:
            issues.append(
                ValidationIssue(
                    category="INVALID_PLAYBOOK_STEPS",
                    location=location,
                    field="execution_steps",
                    problem="Playbook workflow must contain a non-empty 'execution_steps' list.",
                    how_to_fix="Add at least one action step to 'execution_steps'.",
                )
            )
        else:
            for s_idx, step in enumerate(steps):
                if not isinstance(step, dict) or step.get("action") not in _VALID_PLAYBOOK_ACTIONS:
                    issues.append(
                        ValidationIssue(
                            category="UNKNOWN_PLAYBOOK_ACTION",
                            location=location,
                            field=f"execution_steps[{s_idx}].action",
                            problem=f"Invalid playbook step action {step.get('action') if isinstance(step, dict) else step!r}.",
                            how_to_fix=f"Use one of the supported actions: {sorted(_VALID_PLAYBOOK_ACTIONS)}.",
                        )
                    )

    return wf_id.upper()


def _validate_scenario_config_file(file_path: Path, raw_data: dict[str, Any], issues: list[ValidationIssue]) -> None:
    stem = file_path.stem.lower()
    cls_map: list[tuple[str, type[Any]]] = [
        ("s01", S01DisputeConfig),
        ("s02", S02ReassignmentConfig),
        ("s14", S14CompensationConfig),
        ("s24", S24InvalidationConfig),
    ]
    for prefix, cfg_cls in cls_map:
        if stem.startswith(prefix):
            try:
                build_scenario_config(cfg_cls, raw_data)
            except ValueError as exc:
                issues.append(
                    ValidationIssue(
                        category="INVALID_SCENARIO_CONFIG",
                        location=str(file_path),
                        problem=str(exc),
                        how_to_fix=(
                            f"Correct the invalid value or field name in '{file_path.name}' "
                            f"(expected schema: {cfg_cls.__name__})."
                        ),
                    )
                )
            break


def _compute_bundle_digest(
    templates: dict[str, Any],
    manifests: dict[str, Any],
    policies: dict[str, Any],
    workflows: dict[str, Any],
) -> str:
    payload = {
        "templates": templates,
        "manifests": manifests,
        "policies": policies,
        "workflows": workflows,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# =============================================================================
# RUNTIME DISCOVERY & BUNDLE LOADER
# =============================================================================
def _read_active_workspace_state_pointer() -> Path | None:
    """Reads the persisted active workspace `runtime.json` path if present and valid."""
    for state_file in get_workspace_state_candidates():
        if state_file.is_file():
            try:
                raw_state = json.loads(state_file.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(raw_state, dict):
                active_rt = raw_state.get("active_workspace_runtime")
                if isinstance(active_rt, str) and active_rt.strip():
                    target_rt = _resolve_path(active_rt.strip(), state_file.parent)
                    if target_rt.is_file():
                        return target_rt
    return None


LOCAL_RUNTIME_NAME = "runtime.local.json"


def _is_source_checkout(folder: Path) -> bool:
    """True for a clone or source download of this project, whose `runtime.json` is shared through Git."""
    return (folder / "pyproject.toml").is_file() and (
        folder / "src" / "rollback_control" / "defaults" / "runtime.json"
    ).is_file()


def personal_runtime_file(runtime_file: Path) -> Path:
    """
    Where personal settings are saved: the gitignored `runtime.local.json` instead of the shared `runtime.json`
    of a source checkout. Every other runtime file (packaged app, external workspace) is returned unchanged.
    """
    if runtime_file.name == "runtime.json" and _is_source_checkout(runtime_file.parent):
        return runtime_file.with_name(LOCAL_RUNTIME_NAME)
    return runtime_file


def _prefer_local_runtime(runtime_file: Path) -> Path:
    """Use the developer's `runtime.local.json` when it exists (never applied to an explicit `--runtime`)."""
    personal = personal_runtime_file(runtime_file)
    return personal if personal.is_file() else runtime_file


def _discover_runtime_file(
    explicit_runtime: str | Path | None = None,
    *,
    auto_bootstrap_frozen: bool = True,
) -> tuple[Path | None, str, bool]:
    """
    Determines `(runtime_json_path_or_None, source_mode, auto_bootstrapped)`.
    """
    if explicit_runtime is not None:
        rt_path = Path(explicit_runtime).expanduser().resolve()
        if not rt_path.is_file():
            raise WorkspaceConfigError(
                str(rt_path),
                [
                    ValidationIssue(
                        category="MISSING_RUNTIME_FILE",
                        location=str(rt_path),
                        problem="The specified '--runtime' configuration file does not exist.",
                        how_to_fix=(
                            f"Verify the path '{rt_path}', or initialize a workspace with "
                            f"'rollback-control init --dir <input_dir> --out-dir <output_dir>'."
                        ),
                    )
                ],
            )
        return rt_path, "explicit_runtime", False

    # Check CWD for an initialized workspace runtime.json (or CWD/input/runtime.json fallback)
    cwd = Path.cwd().resolve()
    for candidate in (cwd / "runtime.json", cwd / "input" / "runtime.json"):
        if candidate.is_file():
            return _prefer_local_runtime(candidate.resolve()), "workspace", False

    # Standalone binary mode (Windows .exe / Apple macOS executable or .app bundle)
    exe_dir = get_binary_host_dir()
    if exe_dir is not None:
        for candidate in (exe_dir / "runtime.json", exe_dir / "input" / "runtime.json"):
            if candidate.is_file():
                return candidate.resolve(), "workspace", False
        state_rt = _read_active_workspace_state_pointer()
        if state_rt is not None:
            return state_rt, "workspace", False
        if auto_bootstrap_frozen:
            init_res = initialize_workspace()
            return init_res.runtime_file, "workspace", True

    # Python CLI active workspace pointer (remembers workspace initialized via `init` or interactive menu)
    state_rt = _read_active_workspace_state_pointer()
    if state_rt is not None:
        return _prefer_local_runtime(state_rt), "workspace", False

    # Developer / IDE / Library / Empty-dir wheel mode -> read bundled defaults
    return None, "bundled_defaults", False


def _parse_runtime_config(
    raw_rt: dict[str, Any],
    anchor_dir: Path,
    location_label: str,
    runtime_file: Path | None,
    issues: list[ValidationIssue],
) -> RuntimeConfig | None:
    unknown_top = set(raw_rt.keys()) - _ALLOWED_RUNTIME_TOP_KEYS
    if unknown_top:
        issues.append(
            ValidationIssue(
                category="UNKNOWN_RUNTIME_FIELD",
                location=location_label,
                field=sorted(unknown_top)[0],
                problem=f"Unrecognized top-level field(s) in runtime.json: {sorted(unknown_top)}.",
                how_to_fix=f"Remove unknown fields. Allowed top-level fields: {sorted(_ALLOWED_RUNTIME_TOP_KEYS)}.",
            )
        )

    schema_ver = raw_rt.get("schema_version", "1.0")
    if not isinstance(schema_ver, str) or not schema_ver.strip():
        issues.append(
            ValidationIssue(
                category="INVALID_RUNTIME_FIELD",
                location=location_label,
                field="schema_version",
                problem="'schema_version' must be a non-empty string (e.g. '1.0').",
                how_to_fix="Set '\"schema_version\": \"1.0\"' in runtime.json.",
            )
        )

    raw_paths = raw_rt.get("paths")
    if not isinstance(raw_paths, dict):
        issues.append(
            ValidationIssue(
                category="MISSING_RUNTIME_PATHS",
                location=location_label,
                field="paths",
                problem="'runtime.json' must contain a 'paths' object configuring input and output directories.",
                how_to_fix="Add the 'paths' block or run 'rollback-control init --repair'.",
            )
        )
        return None

    clean_paths = {k: v for k, v in raw_paths.items() if not k.startswith("_")}
    unknown_paths = set(clean_paths.keys()) - _ALLOWED_PATHS_KEYS
    if unknown_paths:
        issues.append(
            ValidationIssue(
                category="UNKNOWN_RUNTIME_PATH_KEY",
                location=location_label,
                field=f"paths.{sorted(unknown_paths)[0]}",
                problem=f"Unknown key(s) inside 'paths': {sorted(unknown_paths)}.",
                how_to_fix=f"Allowed 'paths' keys: {sorted(_ALLOWED_PATHS_KEYS)}.",
            )
        )

    req_dir_keys = ("configs_dir", "policies_dir", "templates_dir", "manifests_dir", "workflows_dir", "output_dir")
    resolved_dirs: dict[str, Path] = {}
    for dk in req_dir_keys:
        dval = clean_paths.get(dk)
        if not isinstance(dval, str) or not dval.strip():
            issues.append(
                ValidationIssue(
                    category="MISSING_RUNTIME_PATH",
                    location=location_label,
                    field=f"paths.{dk}",
                    problem=f"'paths.{dk}' must be a non-empty directory path string.",
                    how_to_fix=f"Configure 'paths.{dk}' in runtime.json (e.g. './input/{dk.removesuffix('_dir')}').",
                )
            )
        else:
            resolved_dirs[dk] = _resolve_path(dval, anchor_dir)

    db_path = clean_paths.get("db_path", ":memory:")
    if not isinstance(db_path, str) or not db_path.strip():
        issues.append(
            ValidationIssue(
                category="INVALID_RUNTIME_PATH",
                location=location_label,
                field="paths.db_path",
                problem="'paths.db_path' must be ':memory:', a local SQLite file path, or a database URI.",
                how_to_fix="Set '\"db_path\": \":memory:\"' or configure the 'storage' section in runtime.json.",
            )
        )
        db_path = ":memory:"
    elif db_path != ":memory:":
        if is_database_uri(db_path):
            try:
                parsed_uri = urlsplit(db_path)
                if parsed_uri.password is not None:
                    issues.append(
                        ValidationIssue(
                            category="SECURITY_VIOLATION_SECRET_IN_CONFIG",
                            location=location_label,
                            field="paths.db_path",
                            problem="Plaintext database password embedded inside URI in runtime.json.",
                            how_to_fix=(
                                "Remove the password from runtime.json and supply it via environment variable "
                                "ROLLBACK_CONTROL_DB_PASSWORD_MYSQL / ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL "
                                "(or the shared ROLLBACK_CONTROL_DB_PASSWORD, or ROLLBACK_CONTROL_DB_DSN). "
                                'Windows PowerShell: $env:ROLLBACK_CONTROL_DB_PASSWORD="your_password" | '
                                'macOS Terminal: export ROLLBACK_CONTROL_DB_PASSWORD="your_password"'
                            ),
                        )
                    )
            except ValueError:
                pass
        else:
            db_path = str(_resolve_path(db_path, anchor_dir))

    # Parse optional structured `storage` configuration block (backward-compatible with legacy paths.db_path)
    storage_cfg = _parse_storage_config(
        raw_rt.get("storage"),
        legacy_db_path=db_path,
        anchor_dir=anchor_dir,
        location_label=location_label,
        issues=issues,
    )
    _validate_saved_connections(raw_rt.get("saved_connections"), anchor_dir, location_label, issues)

    raw_engine = {k: v for k, v in (raw_rt.get("engine") or {}).items() if not k.startswith("_")} if isinstance(raw_rt.get("engine", {}), dict) else None
    if raw_engine is None:
        issues.append(
            ValidationIssue(
                category="INVALID_ENGINE_CONFIG",
                location=location_label,
                field="engine",
                problem="'engine' must be a JSON object.",
                how_to_fix="Ensure 'engine' in runtime.json is a JSON object.",
            )
        )
        raw_engine = {}
    else:
        unk_eng = set(raw_engine.keys()) - _ALLOWED_ENGINE_KEYS
        if unk_eng:
            issues.append(
                ValidationIssue(
                    category="UNKNOWN_ENGINE_FIELD",
                    location=location_label,
                    field=f"engine.{sorted(unk_eng)[0]}",
                    problem=f"Unknown engine setting(s): {sorted(unk_eng)}.",
                    how_to_fix=f"Allowed engine settings: {sorted(_ALLOWED_ENGINE_KEYS)}.",
                )
            )

    strict_fresh = raw_engine.get("strict_manifest_freshness", True)
    req_init_exp = raw_engine.get("require_initialized_exposure", True)
    max_cache = raw_engine.get("max_cache_entries", 1024)
    max_ev_log = raw_engine.get("max_event_log_entries", 2048)

    if not isinstance(strict_fresh, bool):
        issues.append(
            ValidationIssue(
                category="INVALID_ENGINE_FIELD",
                location=location_label,
                field="engine.strict_manifest_freshness",
                problem="'strict_manifest_freshness' must be a boolean.",
                how_to_fix="Set 'strict_manifest_freshness' to true or false.",
            )
        )
        strict_fresh = True
    if not isinstance(req_init_exp, bool):
        issues.append(
            ValidationIssue(
                category="INVALID_ENGINE_FIELD",
                location=location_label,
                field="engine.require_initialized_exposure",
                problem="'require_initialized_exposure' must be a boolean.",
                how_to_fix="Set 'require_initialized_exposure' to true or false.",
            )
        )
        req_init_exp = True
    if isinstance(max_cache, bool) or not isinstance(max_cache, int) or max_cache < 16:
        issues.append(
            ValidationIssue(
                category="INVALID_ENGINE_FIELD",
                location=location_label,
                field="engine.max_cache_entries",
                problem="'max_cache_entries' must be an integer >= 16.",
                how_to_fix="Set 'max_cache_entries' to e.g. 1024.",
            )
        )
        max_cache = 1024
    if isinstance(max_ev_log, bool) or not isinstance(max_ev_log, int) or max_ev_log < 16:
        issues.append(
            ValidationIssue(
                category="INVALID_ENGINE_FIELD",
                location=location_label,
                field="engine.max_event_log_entries",
                problem="'max_event_log_entries' must be an integer >= 16.",
                how_to_fix="Set 'max_event_log_entries' to e.g. 2048.",
            )
        )
        max_ev_log = 2048

    raw_scen_cfgs = raw_rt.get("scenario_configs", {})
    scen_cfgs: dict[str, str] = {}
    if not isinstance(raw_scen_cfgs, dict):
        issues.append(
            ValidationIssue(
                category="INVALID_RUNTIME_FIELD",
                location=location_label,
                field="scenario_configs",
                problem="'scenario_configs' must be a JSON object mapping scenario IDs to filenames.",
                how_to_fix="Ensure 'scenario_configs' maps e.g. 'S01': 's01_dispute_overlap.json'.",
            )
        )
    else:
        for sk, sv in raw_scen_cfgs.items():
            if sk.startswith("_"):
                continue
            if not isinstance(sv, str) or not sv.strip():
                issues.append(
                    ValidationIssue(
                        category="INVALID_RUNTIME_FIELD",
                        location=location_label,
                        field=f"scenario_configs.{sk}",
                        problem="Scenario config filename must be a non-empty string.",
                        how_to_fix=f"Provide a valid JSON filename for 'scenario_configs.{sk}'.",
                    )
                )
            else:
                scen_cfgs[sk.upper()] = sv.strip()

    raw_da = raw_rt.get("default_action", {})
    da_cfg = DefaultActionConfig()
    if isinstance(raw_da, dict):
        clean_da = {k: v for k, v in raw_da.items() if not k.startswith("_")}
        unk_da = set(clean_da.keys()) - _ALLOWED_DEFAULT_ACTION_KEYS
        if unk_da:
            issues.append(
                ValidationIssue(
                    category="UNKNOWN_DEFAULT_ACTION_FIELD",
                    location=location_label,
                    field=f"default_action.{sorted(unk_da)[0]}",
                    problem=f"Unknown key(s) in 'default_action': {sorted(unk_da)}.",
                    how_to_fix=f"Allowed keys: {sorted(_ALLOWED_DEFAULT_ACTION_KEYS)}.",
                )
            )
        da_cfg = DefaultActionConfig(
            command=str(clean_da.get("command", "interactive_or_help")),
            scenario=str(clean_da.get("scenario", "S01")),
            mode=str(clean_da.get("mode", "mock")),
            suite=str(clean_da.get("suite", "acceptance")),
        )

    if len(resolved_dirs) != len(req_dir_keys):
        return None

    # Infer common input_root if all 5 input dirs share the same parent directory
    parents = {
        resolved_dirs["configs_dir"].parent,
        resolved_dirs["policies_dir"].parent,
        resolved_dirs["templates_dir"].parent,
        resolved_dirs["manifests_dir"].parent,
        resolved_dirs["workflows_dir"].parent,
    }
    inferred_input_root = next(iter(parents)) if len(parents) == 1 else None

    return RuntimeConfig(
        schema_version=str(schema_ver),
        paths=RuntimePaths(
            configs_dir=resolved_dirs["configs_dir"],
            policies_dir=resolved_dirs["policies_dir"],
            templates_dir=resolved_dirs["templates_dir"],
            manifests_dir=resolved_dirs["manifests_dir"],
            workflows_dir=resolved_dirs["workflows_dir"],
            output_dir=resolved_dirs["output_dir"],
            db_path=db_path,
            input_root=inferred_input_root,
        ),
        scenario_configs=scen_cfgs,
        engine=EngineSettings(
            strict_manifest_freshness=strict_fresh,
            require_initialized_exposure=req_init_exp,
            max_cache_entries=max_cache,
            max_event_log_entries=max_ev_log,
        ),
        default_action=da_cfg,
        storage=storage_cfg,
        runtime_file=runtime_file,
        workspace_root=anchor_dir,
    )


def load_bundled_default_bundle() -> RuntimeBundle:
    """Loads the canonical internal `rollback_control.defaults` bundle (Developer / Library Mode)."""
    raw_rt = load_bundled_json("runtime.json")
    templates = load_bundled_json("templates", "approved_templates.json")
    manifests = load_bundled_json("manifests", "provider_manifests.json")
    policies = load_bundled_json("policies", "default_policy.json")
    workflows: dict[str, dict[str, Any]] = {}
    for wf_file in (
        "s01_workflow.json",
        "s02_workflow.json",
        "s14_workflow.json",
        "s24_workflow.json",
        "s05_custom_playbook.json",
    ):
        wf_obj = load_bundled_json("workflows", wf_file)
        workflows[str(wf_obj["workflow_id"]).upper()] = wf_obj

    issues: list[ValidationIssue] = []
    cwd = Path.cwd().resolve()
    defaults_file = getattr(_defaults_pkg, "__file__", None)
    defaults_anchor = Path(defaults_file).resolve().parent if defaults_file else cwd
    rt_cfg = _parse_runtime_config(raw_rt, defaults_anchor, "rollback_control.defaults/runtime.json", None, issues)
    if issues or rt_cfg is None:
        raise WorkspaceConfigError("rollback_control.defaults", issues)
    raw_out_dir = str((raw_rt.get("paths") or {}).get("output_dir", "output"))
    rt_cfg = replace(
        rt_cfg,
        paths=replace(rt_cfg.paths, output_dir=_resolve_path(raw_out_dir, cwd)),
        workspace_root=cwd,
    )

    digest = _compute_bundle_digest(templates, manifests, policies, workflows)
    return RuntimeBundle(
        runtime_config=rt_cfg,
        source_mode="bundled_defaults",
        templates=copy.deepcopy(templates),
        manifests=copy.deepcopy(manifests),
        policies=copy.deepcopy(policies),
        workflows=copy.deepcopy(workflows),
        config_digest=digest,
        auto_bootstrapped=False,
    )


def load_runtime_bundle(
    explicit_runtime: str | Path | None = None,
    *,
    auto_bootstrap_frozen: bool = True,
) -> RuntimeBundle:
    """
    Discovers, loads, merges, and strictly 4-layer validates the active runtime bundle.
    Raises `WorkspaceConfigError` with human-readable fix instructions if any file is missing or invalid.
    """
    rt_file, source_mode, auto_bootstrapped = _discover_runtime_file(
        explicit_runtime,
        auto_bootstrap_frozen=auto_bootstrap_frozen,
    )
    if rt_file is None:
        return load_bundled_default_bundle()

    issues: list[ValidationIssue] = []
    raw_rt = _read_and_parse_json_object(rt_file, issues)
    if raw_rt is None:
        raise WorkspaceConfigError(str(rt_file.parent), issues)

    # Follow 1-hop pointer `active_workspace_runtime` when standalone binary points to e.g. D:/org_workspace/runtime.json
    active_target = raw_rt.get("active_workspace_runtime")
    if isinstance(active_target, str) and active_target.strip():
        target_path = _resolve_path(active_target.strip(), rt_file.parent)
        if target_path != rt_file:
            if not target_path.is_file():
                raise WorkspaceConfigError(
                    str(rt_file.parent),
                    [
                        ValidationIssue(
                            category="BROKEN_WORKSPACE_POINTER",
                            location=str(rt_file),
                            field="active_workspace_runtime",
                            problem=f"Active workspace runtime file '{target_path}' was moved or deleted.",
                            how_to_fix=(
                                f"Restore '{target_path}', delete '{rt_file}' to reset local defaults, "
                                "or re-run 'rollback-control init --dir <input_dir> --out-dir <output_dir>'."
                            ),
                        )
                    ],
                )
            rt_file = target_path
            raw_rt = _read_and_parse_json_object(rt_file, issues)
            if raw_rt is None:
                raise WorkspaceConfigError(str(rt_file.parent), issues)

    rt_cfg = _parse_runtime_config(raw_rt, rt_file.parent, str(rt_file), rt_file, issues)
    if rt_cfg is None:
        raise WorkspaceConfigError(str(rt_file.parent), issues)

    repair_hint = _repair_cmd_hint(rt_cfg.paths.input_root, rt_cfg.paths.output_dir)

    # Layer 1: Verify required input directories exist and contain JSON definitions
    dir_Specs = [
        ("configs_dir", rt_cfg.paths.configs_dir, "scenario input configs"),
        ("policies_dir", rt_cfg.paths.policies_dir, "organization recovery policies"),
        ("templates_dir", rt_cfg.paths.templates_dir, "approved notification templates"),
        ("manifests_dir", rt_cfg.paths.manifests_dir, "provider capability manifests"),
        ("workflows_dir", rt_cfg.paths.workflows_dir, "workflow graph definitions"),
    ]
    dir_files: dict[str, list[Path]] = {}
    for field_name, dpath, desc in dir_Specs:
        if not dpath.is_dir():
            issues.append(
                ValidationIssue(
                    category="MISSING_INPUT_DIRECTORY",
                    location=str(dpath),
                    field=f"paths.{field_name}",
                    problem=f"Required {desc} directory was not found at '{dpath}'.",
                    how_to_fix=f"Create '{dpath}' with valid JSON files, or run: {repair_hint}",
                )
            )
            dir_files[field_name] = []
        else:
            jfiles = sorted(
                p
                for p in dpath.iterdir()
                if p.is_file() and not p.name.startswith(".") and p.suffix.lower() == ".json"
            )
            if not jfiles:
                issues.append(
                    ValidationIssue(
                        category="EMPTY_INPUT_DIRECTORY",
                        location=str(dpath),
                        field=f"paths.{field_name}",
                        problem=f"Directory '{dpath}' contains zero '.json' files for {desc}.",
                        how_to_fix=f"Restore the default JSON file(s) inside '{dpath}', or run: {repair_hint}",
                    )
                )
            dir_files[field_name] = jfiles

    # Verify mapped scenario_configs exist inside configs_dir
    if rt_cfg.paths.configs_dir.is_dir():
        for scen_key, cfg_filename in sorted(rt_cfg.scenario_configs.items()):
            expected_cfg = rt_cfg.paths.configs_dir / cfg_filename
            if not expected_cfg.is_file():
                issues.append(
                    ValidationIssue(
                        category="MISSING_SCENARIO_CONFIG_FILE",
                        location=str(expected_cfg),
                        field=f"scenario_configs.{scen_key}",
                        problem=f"Default scenario config '{cfg_filename}' for {scen_key} is missing in '{rt_cfg.paths.configs_dir}'.",
                        how_to_fix=f"Restore '{cfg_filename}' or run: {repair_hint}",
                    )
                )

    # Layer 2 & 3: Load & validate templates, manifests, policies, workflows, and scenario configs
    templates: dict[str, dict[str, Any]] = {}
    for tfile in dir_files["templates_dir"]:
        tdata = _read_and_parse_json_object(tfile, issues)
        if tdata is not None:
            for tpl_id, tpl_spec in tdata.items():
                if validate_template_definition(tpl_id, tpl_spec, str(tfile), issues):
                    templates[tpl_id] = {k: v for k, v in tpl_spec.items() if not k.startswith("_")}

    manifests: dict[str, dict[str, Any]] = {}
    for mfile in dir_files["manifests_dir"]:
        mdata = _read_and_parse_json_object(mfile, issues)
        if mdata is not None:
            for m_key, m_spec in mdata.items():
                _validate_manifest_definition(m_key, m_spec, str(mfile), issues)
                if isinstance(m_spec, dict) and isinstance(m_spec.get("participant_id"), str):
                    manifests[m_key] = {k: v for k, v in m_spec.items() if not k.startswith("_")}

    participant_index = {
        m["participant_id"]: m for m in manifests.values() if isinstance(m.get("participant_id"), str)
    }

    merged_policies: dict[str, Any] = {}
    for pfile in dir_files["policies_dir"]:
        pdata = _read_and_parse_json_object(pfile, issues)
        if pdata is not None:
            _validate_policy_object(pdata, str(pfile), templates, participant_index, issues)
            if not merged_policies:
                merged_policies = copy.deepcopy(pdata)
            else:
                if "policy_revision" in pdata:
                    merged_policies["policy_revision"] = pdata["policy_revision"]
                if isinstance(pdata.get("scenarios"), dict):
                    merged_policies.setdefault("scenarios", {}).update(copy.deepcopy(pdata["scenarios"]))

    workflows: dict[str, dict[str, Any]] = {}
    for wfile in dir_files["workflows_dir"]:
        wdata = _read_and_parse_json_object(wfile, issues)
        if wdata is not None:
            wf_key = _validate_workflow_object(wdata, str(wfile), templates, participant_index, issues)
            if wf_key:
                workflows[wf_key] = copy.deepcopy(wdata)
                # Also index by filename stem if distinct so `--scenario my_custom_flow` resolves cleanly
                stem_key = wfile.stem.upper()
                if stem_key not in workflows:
                    workflows[stem_key] = copy.deepcopy(wdata)

    for cfile in dir_files["configs_dir"]:
        cdata = _read_and_parse_json_object(cfile, issues)
        if cdata is not None:
            _validate_scenario_config_file(cfile, cdata, issues)

    if issues:
        raise WorkspaceConfigError(str(rt_cfg.workspace_root), issues)

    digest = _compute_bundle_digest(templates, manifests, merged_policies, workflows)
    return RuntimeBundle(
        runtime_config=rt_cfg,
        source_mode=source_mode,
        templates=templates,
        manifests=manifests,
        policies=merged_policies,
        workflows=workflows,
        config_digest=digest,
        auto_bootstrapped=auto_bootstrapped,
    )


def resolve_scenario_config_path(
    bundle: RuntimeBundle,
    scenario_key: str,
    explicit_config: str | None = None,
) -> Path | None:
    """
    Resolves `--config <arg>` (checking CWD/exact path first, then `<configs_dir>/<arg>`),
    or returns the mapped workspace default config when running in external workspace mode.
    """
    if explicit_config is not None:
        direct = Path(explicit_config).expanduser()
        if direct.is_file():
            return direct.resolve()
        if not direct.is_absolute():
            in_configs = (bundle.runtime_config.paths.configs_dir / direct).resolve()
            if in_configs.is_file():
                return in_configs
        raise FileNotFoundError(
            f"Configuration file not found: {explicit_config} "
            f"(checked '{direct}' and '{bundle.runtime_config.paths.configs_dir / direct.name}')"
        )

    if bundle.source_mode != "bundled_defaults":
        norm_map = {"SCENARIO_1": "S01", "DISPUTE_OVERLAP": "S01", "SCENARIO_2": "S02", "REASSIGNMENT": "S02", "SCENARIO_14": "S14", "SCENARIO_24": "S24"}
        canonical = norm_map.get(scenario_key.upper(), scenario_key.upper())
        mapped_name = bundle.runtime_config.scenario_configs.get(canonical)
        if mapped_name:
            candidate = (bundle.runtime_config.paths.configs_dir / mapped_name).resolve()
            if candidate.is_file():
                return candidate
    return None


# =============================================================================
# STORAGE CONFIGURATION PARSER, ENV/DOTENV CREDENTIAL RESOLVER & WRITER
# =============================================================================
def storage_config_from_dsn(
    dsn: str,
    *,
    base: StorageConfig | None = None,
    trace_sink: str | None = None,
) -> StorageConfig:
    """Converts a DSN/path string (`:memory:`, file path, `sqlite:///`, `postgresql://`, `mysql://`) into a `StorageConfig`."""
    cleaned = dsn.strip()
    eff_sink = trace_sink if trace_sink is not None else (base.trace_sink if base is not None else "auto")
    if cleaned == ":memory:":
        return StorageConfig(
            backend="memory",
            dsn=":memory:",
            sqlite_file=":memory:",
            trace_sink=eff_sink,
        )
    if is_database_uri(cleaned):
        scheme = cleaned.split("://", 1)[0].strip().lower()
        if scheme == "sqlite":
            path_part = cleaned.split("://", 1)[1].removeprefix("/")
            if not path_part or path_part == ":memory:":
                return StorageConfig(backend="memory", dsn=":memory:", sqlite_file=":memory:", trace_sink=eff_sink)
            return StorageConfig(backend="sqlite", dsn=cleaned, sqlite_file=path_part, trace_sink=eff_sink)
        if scheme in ("postgresql", "postgres"):
            parsed = urlsplit(cleaned)
            return StorageConfig(
                backend="postgresql",
                dsn=cleaned,
                host=parsed.hostname or (base.host if base else "localhost"),
                port=parsed.port or (base.port if base else 5432),
                database=parsed.path.lstrip("/") or (base.database if base else "rollback_control"),
                username=parsed.username or (base.username if base else ""),
                password=parsed.password,
                ssl_mode=base.ssl_mode if base else "prefer",
                ssl_ca=base.ssl_ca if base else None,
                connect_timeout_sec=base.connect_timeout_sec if base else 10,
                pool_min_size=base.pool_min_size if base else 1,
                pool_max_size=base.pool_max_size if base else 10,
                auto_migrate=base.auto_migrate if base else True,
                trace_sink=eff_sink,
            )
        if scheme in ("mysql", "mysql+pymysql"):
            parsed = urlsplit(cleaned)
            return StorageConfig(
                backend="mysql",
                dsn=cleaned,
                host=parsed.hostname or (base.host if base else "localhost"),
                port=parsed.port or (base.port if base else 3306),
                database=parsed.path.lstrip("/") or (base.database if base else "rollback_control"),
                username=parsed.username or (base.username if base else ""),
                password=parsed.password,
                ssl_mode=base.ssl_mode if base else "prefer",
                ssl_ca=base.ssl_ca if base else None,
                connect_timeout_sec=base.connect_timeout_sec if base else 10,
                pool_min_size=base.pool_min_size if base else 1,
                pool_max_size=base.pool_max_size if base else 10,
                auto_migrate=base.auto_migrate if base else True,
                trace_sink=eff_sink,
            )
        # Custom registered URI scheme
        return StorageConfig(backend=scheme, dsn=cleaned, trace_sink=eff_sink)

    return StorageConfig(
        backend="sqlite",
        dsn=cleaned,
        sqlite_file=cleaned,
        trace_sink=eff_sink,
    )


def _parse_storage_config(
    raw_storage: Any,
    *,
    legacy_db_path: str,
    anchor_dir: Path,
    location_label: str,
    issues: list[ValidationIssue],
) -> StorageConfig:
    """Validates and parses the optional `storage` block in `runtime.json` with legacy `paths.db_path` fallback."""
    if raw_storage is None:
        if legacy_db_path and legacy_db_path != ":memory:":
            return storage_config_from_dsn(legacy_db_path)
        return StorageConfig()

    if not isinstance(raw_storage, dict):
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_CONFIG",
                location=location_label,
                field="storage",
                problem="'storage' must be a JSON object.",
                how_to_fix="Configure 'storage' as a JSON object with 'backend' ('memory', 'sqlite', 'postgresql', or 'mysql').",
            )
        )
        return StorageConfig()

    clean = {k: v for k, v in raw_storage.items() if not str(k).startswith("_")}
    unknown = set(clean.keys()) - _ALLOWED_STORAGE_KEYS
    if unknown:
        issues.append(
            ValidationIssue(
                category="UNKNOWN_STORAGE_FIELD",
                location=location_label,
                field=f"storage.{sorted(unknown)[0]}",
                problem=f"Unknown field(s) in 'storage': {sorted(unknown)}.",
                how_to_fix=f"Allowed 'storage' fields: {sorted(_ALLOWED_STORAGE_KEYS)}.",
            )
        )

    backend_raw = clean.get("backend", "memory")
    if not isinstance(backend_raw, str) or backend_raw.strip().lower() not in VALID_STORAGE_BACKENDS:
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.backend",
                problem=f"Invalid storage backend {backend_raw!r}.",
                how_to_fix=f"Set 'storage.backend' to one of {sorted(VALID_STORAGE_BACKENDS)}.",
            )
        )
        backend = "memory"
    else:
        backend = backend_raw.strip().lower()

    trace_sink_raw = clean.get("trace_sink", "auto")
    if not isinstance(trace_sink_raw, str) or trace_sink_raw.strip().lower() not in VALID_TRACE_SINKS:
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.trace_sink",
                problem=f"Invalid trace_sink {trace_sink_raw!r}.",
                how_to_fix=f"Set 'storage.trace_sink' to one of {sorted(VALID_TRACE_SINKS)}.",
            )
        )
        trace_sink = "auto"
    else:
        trace_sink = trace_sink_raw.strip().lower()

    # Legacy compatibility: if storage.backend stayed 'memory' but user explicitly customized paths.db_path
    if backend == "memory" and legacy_db_path and legacy_db_path != ":memory:":
        return storage_config_from_dsn(legacy_db_path, trace_sink=trace_sink)

    sqlite_file_raw = clean.get("sqlite_file", ":memory:")
    if not isinstance(sqlite_file_raw, str) or not sqlite_file_raw.strip():
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.sqlite_file",
                problem="'storage.sqlite_file' must be ':memory:' or a valid local file path.",
                how_to_fix="Set 'storage.sqlite_file' to e.g. './output/rollback_control.db'.",
            )
        )
        sqlite_file = ":memory:"
    elif sqlite_file_raw.strip() == ":memory:" or is_database_uri(sqlite_file_raw.strip()):
        sqlite_file = sqlite_file_raw.strip()
    else:
        sqlite_file = str(_resolve_path(sqlite_file_raw.strip(), anchor_dir))

    raw_host = clean.get("host", "localhost")
    if not isinstance(raw_host, str) or not raw_host.strip():
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.host",
                problem=f"'storage.host' must be a non-empty hostname or IP string (got {raw_host!r}).",
                how_to_fix="Set 'storage.host' to e.g. 'localhost' or your database server hostname.",
            )
        )
        host = "localhost"
    else:
        host = raw_host.strip()

    default_port = 5432 if backend == "postgresql" else (3306 if backend == "mysql" else None)
    raw_port = clean.get("port", default_port)
    port: int | None = default_port
    if raw_port is not None:
        if isinstance(raw_port, bool) or not isinstance(raw_port, int) or not (1 <= raw_port <= 65535):
            issues.append(
                ValidationIssue(
                    category="INVALID_STORAGE_FIELD",
                    location=location_label,
                    field="storage.port",
                    problem=f"'storage.port' must be an integer between 1 and 65535 (got {raw_port!r}).",
                    how_to_fix="Use 5432 for PostgreSQL or 3306 for MySQL (or your organization's custom port).",
                )
            )
        else:
            port = raw_port

    raw_database = clean.get("database", "rollback_control")
    if not isinstance(raw_database, str):
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.database",
                problem=f"'storage.database' must be a string (got {type(raw_database).__name__}).",
                how_to_fix="Set 'storage.database' to your target database name (e.g. 'rollback_control').",
            )
        )
        database = ""
    else:
        database = raw_database.strip()

    raw_username = clean.get("username", "")
    if not isinstance(raw_username, str):
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.username",
                problem=f"'storage.username' must be a string (got {type(raw_username).__name__}).",
                how_to_fix="Set 'storage.username' to your database username string.",
            )
        )
        username = ""
    else:
        username = raw_username.strip()

    raw_password_env = clean.get("password_env", "ROLLBACK_CONTROL_DB_PASSWORD")
    if not isinstance(raw_password_env, str) or not raw_password_env.strip():
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.password_env",
                problem="'storage.password_env' must be a non-empty environment variable name string.",
                how_to_fix="Set 'storage.password_env' to e.g. 'ROLLBACK_CONTROL_DB_PASSWORD'.",
            )
        )
        password_env = "ROLLBACK_CONTROL_DB_PASSWORD"
    else:
        password_env = raw_password_env.strip()

    raw_dsn_env = clean.get("dsn_env", "ROLLBACK_CONTROL_DB_DSN")
    if not isinstance(raw_dsn_env, str) or not raw_dsn_env.strip():
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.dsn_env",
                problem="'storage.dsn_env' must be a non-empty environment variable name string.",
                how_to_fix="Set 'storage.dsn_env' to e.g. 'ROLLBACK_CONTROL_DB_DSN'.",
            )
        )
        dsn_env = "ROLLBACK_CONTROL_DB_DSN"
    else:
        dsn_env = raw_dsn_env.strip()

    raw_ssl_mode = clean.get("ssl_mode", "prefer")
    if not isinstance(raw_ssl_mode, str) or raw_ssl_mode.strip().lower() not in VALID_SSL_MODES:
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.ssl_mode",
                problem=f"Invalid 'storage.ssl_mode' {raw_ssl_mode!r}.",
                how_to_fix=f"Set 'storage.ssl_mode' to one of {sorted(VALID_SSL_MODES)}.",
            )
        )
        ssl_mode = "prefer"
    else:
        ssl_mode = raw_ssl_mode.strip().lower()
    raw_ssl_ca = clean.get("ssl_ca")
    ssl_ca: str | None = None
    if raw_ssl_ca is not None:
        if not isinstance(raw_ssl_ca, str) or not raw_ssl_ca.strip():
            issues.append(
                ValidationIssue(
                    category="INVALID_STORAGE_FIELD",
                    location=location_label,
                    field="storage.ssl_ca",
                    problem="'storage.ssl_ca' must be a non-empty path to a PEM CA certificate file.",
                    how_to_fix="Provide the path to your organization's CA certificate or remove 'ssl_ca'.",
                )
            )
        else:
            ssl_ca = str(_resolve_path(raw_ssl_ca.strip(), anchor_dir))

    connect_timeout = clean.get("connect_timeout_sec", 10)
    if isinstance(connect_timeout, bool) or not isinstance(connect_timeout, int) or connect_timeout < 1:
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.connect_timeout_sec",
                problem="'storage.connect_timeout_sec' must be a positive integer.",
                how_to_fix="Set 'storage.connect_timeout_sec' to e.g. 10.",
            )
        )
        connect_timeout = 10

    pool_min = clean.get("pool_min_size", 1)
    if isinstance(pool_min, bool) or not isinstance(pool_min, int) or pool_min < 1:
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.pool_min_size",
                problem="'storage.pool_min_size' must be an integer >= 1.",
                how_to_fix="Set 'storage.pool_min_size' to 1 or higher.",
            )
        )
        pool_min = 1

    pool_max = clean.get("pool_max_size", 10)
    if isinstance(pool_max, bool) or not isinstance(pool_max, int) or pool_max < pool_min:
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.pool_max_size",
                problem=f"'storage.pool_max_size' must be an integer >= pool_min_size ({pool_min}).",
                how_to_fix=f"Set 'storage.pool_max_size' to at least {pool_min} (e.g. 10).",
            )
        )
        pool_max = max(10, pool_min)

    auto_migrate = clean.get("auto_migrate", True)
    if not isinstance(auto_migrate, bool):
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.auto_migrate",
                problem="'storage.auto_migrate' must be a boolean (true or false).",
                how_to_fix="Set 'storage.auto_migrate' to true (auto-create tables) or false (DBA-managed schema).",
            )
        )
        auto_migrate = True

    if backend in ("postgresql", "mysql") and not database:
        issues.append(
            ValidationIssue(
                category="MISSING_STORAGE_FIELD",
                location=location_label,
                field="storage.database",
                problem=f"'storage.database' must be a non-empty database name when backend is '{backend}'.",
                how_to_fix="Set 'storage.database' to your target database name (e.g. 'rollback_control').",
            )
        )

    cfg = StorageConfig(
        backend=backend,
        dsn=None,
        sqlite_file=sqlite_file,
        host=host,
        port=port,
        database=database or "rollback_control",
        username=username,
        password=None,
        password_env=password_env,
        dsn_env=dsn_env,
        ssl_mode=ssl_mode,
        ssl_ca=ssl_ca,
        connect_timeout_sec=connect_timeout,
        pool_min_size=pool_min,
        pool_max_size=pool_max,
        auto_migrate=auto_migrate,
        trace_sink=trace_sink,
    )
    if cfg.is_memory and cfg.trace_sink == "db":
        issues.append(
            ValidationIssue(
                category="INVALID_STORAGE_FIELD",
                location=location_label,
                field="storage.trace_sink",
                problem="'storage.trace_sink' cannot be 'db' when using an ephemeral in-memory database.",
                how_to_fix="Set 'storage.trace_sink' to 'auto' or 'disk', or configure a persistent database backend.",
            )
        )
    return cfg


def _validate_saved_connections(
    raw: Any, anchor_dir: Path, location_label: str, issues: list[ValidationIssue]
) -> None:
    """Validate the optional `saved_connections` list with the same field rules as the active `storage` block."""
    if raw is None:
        return

    def _reject(field_name: str, problem: str, how_to_fix: str) -> None:
        issues.append(
            ValidationIssue(
                category="INVALID_SAVED_CONNECTION",
                location=location_label,
                field=field_name,
                problem=problem,
                how_to_fix=how_to_fix,
            )
        )

    if not isinstance(raw, list):
        _reject("saved_connections", "'saved_connections' must be a JSON list.", "Use [] or remove 'saved_connections'.")
        return
    for idx, entry in enumerate(raw):
        label = f"saved_connections[{idx}]"
        if not isinstance(entry, dict):
            _reject(label, f"'{label}' must be a JSON object.", f"Remove '{label}' and add it again with menu [9].")
            continue
        unknown = sorted(k for k in entry if not str(k).startswith("_") and k not in _CONNECTION_KEYS)
        if unknown:
            _reject(f"{label}.{unknown[0]}", f"Unknown field(s): {unknown}.", f"Allowed fields: {list(_CONNECTION_KEYS)}.")
        if entry.get("backend") not in ("postgresql", "mysql"):
            _reject(
                f"{label}.backend",
                f"Invalid saved connection backend {entry.get('backend')!r}.",
                "Use 'postgresql' or 'mysql'.",
            )
            continue
        entry_issues: list[ValidationIssue] = []
        known = {k: v for k, v in entry.items() if k in _CONNECTION_KEYS}
        _parse_storage_config(
            known, legacy_db_path=":memory:", anchor_dir=anchor_dir, location_label=location_label, issues=entry_issues
        )
        issues.extend(
            replace(i, field=(i.field or "storage").replace("storage", label, 1), problem=i.problem.replace("storage.", f"{label}."))
            for i in entry_issues
        )


def _load_workspace_dotenv(workspace_root: Path) -> dict[str, str]:
    """
    Pure-Python parser for an optional workspace-local `.env` file (zero external deps).
    Supports `KEY=VALUE`, quoted values, and `#` comments.
    """
    env_file = workspace_root / ".env"
    if not env_file.is_file():
        return {}
    result: dict[str, str] = {}
    try:
        if os.name != "nt":
            mode = stat.S_IMODE(env_file.stat().st_mode)
            if mode & (stat.S_IRGRP | stat.S_IROTH):
                print(
                    f"[WARN] Workspace secrets file '{env_file}' is readable by group/others "
                    f"(chmod 600 '{env_file}' recommended).",
                    file=sys.stderr,
                )
        for raw_line in env_file.read_text(encoding="utf-8-sig").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            if key.startswith("export "):
                key = key[7:].strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            if key:
                result[key] = val
    except OSError:
        return {}
    return result


# Session-only database passwords (interactive console). Held in this process's memory only — never written
# to runtime.json, .env, logs or os.environ (child processes must not inherit it, and `doctor` audits
# os.environ for password-like names). Cleared when the console exits; gone with the process in any case.
_SessionPasswordKey = tuple[str, str, int | None, str]
_SESSION_DB_PASSWORDS: dict[_SessionPasswordKey, str] = {}


def _session_password_key(cfg: StorageConfig) -> _SessionPasswordKey:
    return (cfg.backend, (cfg.host or "localhost").lower(), cfg.port, cfg.username)


def remember_session_db_password(cfg: StorageConfig, password: str) -> None:
    """Keep a verified password in memory for the rest of this console session (same backend/host/port/user)."""
    if cfg.is_external_database:
        _SESSION_DB_PASSWORDS[_session_password_key(cfg)] = password


def forget_session_db_passwords() -> None:
    """Drop every session-held database password (called when the interactive console exits)."""
    _SESSION_DB_PASSWORDS.clear()


def session_db_password(cfg: StorageConfig) -> str | None:
    """The password verified earlier in this console session for the same backend/host/port/user, if any."""
    return _SESSION_DB_PASSWORDS.get(_session_password_key(cfg)) if cfg.is_external_database else None


SHARED_DB_PASSWORD_ENV = "ROLLBACK_CONTROL_DB_PASSWORD"
_CLIENT_PASSWORD_ENV = {"mysql": "MYSQL_PWD", "postgresql": "PGPASSWORD"}


def db_password_variable_names(cfg: StorageConfig) -> list[str]:
    """Environment / `.env` names searched for the password of `cfg`'s database, in priority order."""
    backend = cfg.backend.strip().lower()
    names: list[str] = []
    custom = (cfg.password_env or "").strip()
    if custom and custom != SHARED_DB_PASSWORD_ENV:
        names.append(custom)
    names += [f"{SHARED_DB_PASSWORD_ENV}_{backend.upper()}", SHARED_DB_PASSWORD_ENV, _CLIENT_PASSWORD_ENV[backend]]
    return list(dict.fromkeys(names))


_WINDOWS_ENVIRONMENT_KEYS = (
    ("HKEY_CURRENT_USER", r"Environment"),
    ("HKEY_LOCAL_MACHINE", r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
)


def _saved_windows_variable_names() -> set[str]:
    """
    Names (upper-cased) of non-empty user and system environment variables saved in the Windows registry.

    Only names are returned; values are read solely to skip empty entries and are discarded at once.
    Returns an empty set on other operating systems or if the registry cannot be read.
    """
    if sys.platform != "win32":  # also tells type checkers that winreg exists only below this line
        return set()
    import winreg

    names: set[str] = set()
    for hive_name, sub_key in _WINDOWS_ENVIRONMENT_KEYS:
        try:
            with winreg.OpenKey(getattr(winreg, hive_name), sub_key) as key:
                index = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, index)
                    except OSError:
                        break
                    index += 1
                    if isinstance(value, str) and value.strip():
                        names.add(name.upper())
        except OSError:
            continue
    return names


def password_variable_restart_hint(cfg: StorageConfig) -> str | None:
    """
    A note for the password prompt when a password variable for `cfg`'s database is saved in the Windows user or
    system settings but is missing from this process, which happens when the program (or the terminal / IDE that
    started it) was already running when the variable was set. Never reads or returns the password itself.
    """
    if not cfg.is_external_database:
        return None
    saved = _saved_windows_variable_names()
    if not saved:
        return None
    for name in db_password_variable_names(cfg):
        if name.upper() in saved and not (os.environ.get(name) or "").strip():
            return (
                f"[NOTE] {name} is saved in your Windows settings, but this program was started before it was set, "
                "so it cannot see it yet. Close and reopen this window (or your IDE), then start the application "
                "again to use it. You can also type the password now."
            )
    return None


def lookup_db_password(bundle: RuntimeBundle, cfg: StorageConfig) -> tuple[str | None, str | None]:
    """
    Find a stored database password without prompting, each name checked in the OS environment first and then
    in the workspace `.env` file:
      1. a custom `storage.password_env` name (only when changed from the default),
      2. the database-specific ROLLBACK_CONTROL_DB_PASSWORD_MYSQL / ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL,
         so one machine can keep different MySQL and PostgreSQL passwords,
      3. the shared ROLLBACK_CONTROL_DB_PASSWORD,
      4. the client-standard MYSQL_PWD / PGPASSWORD.
    A database never reads the other database's variables.

    Returns `(password, source)` where `source` names where it was found (never the value), or `(None, None)`.
    """
    if not cfg.is_external_database:
        return None, None
    workspace_root = bundle.runtime_config.workspace_root
    dotenv_vals = _load_workspace_dotenv(workspace_root)
    for var_name in db_password_variable_names(cfg):
        env_val = os.environ.get(var_name)
        if env_val is not None and env_val.strip():
            return env_val.strip(), f"environment variable {var_name}"
        dot_val = dotenv_vals.get(var_name)
        if dot_val is not None and dot_val.strip():
            return dot_val.strip(), f"{var_name} in {workspace_root / '.env'}"
    return None, None


def resolve_runtime_storage_config(
    bundle: RuntimeBundle,
    *,
    db_override: str | None = None,
    backend_override: str | None = None,
    trace_sink_override: str | None = None,
    interactive_prompt: bool = False,
) -> StorageConfig:
    """
    Resolves the effective `StorageConfig` with credentials for execution using deterministic precedence:
      1. CLI `--db` / `--storage-backend` / `--trace-sink`
      2. Env var `ROLLBACK_CONTROL_DB_DSN` (or `storage.dsn_env`) / `ROLLBACK_CONTROL_DB_BACKEND`
      3. Active workspace `runtime.json` (`storage` section or legacy `paths.db_path`)
      4. Default in-memory SQLite (`backend='memory'`, `trace_sink='auto'`)
    """
    base = bundle.runtime_config.storage
    dotenv_vals = _load_workspace_dotenv(bundle.runtime_config.workspace_root)
    eff_sink = trace_sink_override.strip().lower() if trace_sink_override else base.trace_sink

    def _lookup_env(var_name: str) -> str | None:
        if not var_name:
            return None
        val = os.environ.get(var_name)
        if val is not None and val.strip():
            return val.strip()
        dv = dotenv_vals.get(var_name)
        if dv is not None and dv.strip():
            return dv.strip()
        return None

    cfg: StorageConfig
    norm_backend_override = (
        backend_override.strip().lower()
        if isinstance(backend_override, str) and backend_override.strip()
        else None
    )
    if db_override is not None and db_override.strip():
        cfg = storage_config_from_dsn(db_override.strip(), base=base, trace_sink=eff_sink)
    else:
        env_dsn = _lookup_env(base.dsn_env) if norm_backend_override != "memory" else None
        env_cfg = storage_config_from_dsn(env_dsn, base=base, trace_sink=eff_sink) if env_dsn else None
        if env_cfg is not None and (norm_backend_override is None or env_cfg.backend == norm_backend_override):
            cfg = env_cfg
        else:
            env_backend = _lookup_env("ROLLBACK_CONTROL_DB_BACKEND")
            chosen_backend = (norm_backend_override or env_backend or base.backend).strip().lower()
            cfg = replace(base, backend=chosen_backend, trace_sink=eff_sink)
            if chosen_backend != base.backend:
                cfg = replace(cfg, dsn=None, port=None)
            if chosen_backend == "memory":
                cfg = replace(cfg, dsn=":memory:", sqlite_file=":memory:")
            elif chosen_backend in ("postgresql", "mysql") and cfg.port is None:
                cfg = replace(cfg, port=5432 if chosen_backend == "postgresql" else 3306)

    # Resolve password for external DB backends: session memory (a choice the user confirmed in this console
    # session wins) -> env / workspace .env (see db_password_variable_names) -> optional masked prompt
    if cfg.is_external_database and cfg.password is None:
        pwd = session_db_password(cfg)
        if pwd is None:
            pwd = lookup_db_password(bundle, cfg)[0]
        if pwd is None and interactive_prompt and sys.stdin is not None and sys.stdin.isatty():
            hint = password_variable_restart_hint(cfg)
            if hint:
                print(hint, file=sys.stderr)
            try:
                entered = getpass.getpass(
                    f"Enter password for {cfg.backend} user '{cfg.username or '(default)'}' on {cfg.host}: "
                )
                if entered:
                    pwd = entered
            except (EOFError, KeyboardInterrupt):
                pass
        if pwd is not None:
            cfg = replace(cfg, password=pwd)
            if cfg.dsn is not None:
                # Rebuild DSN with resolved password when DSN had no embedded password
                parsed = urlsplit(cfg.dsn)
                if parsed.password is None:
                    cfg = replace(cfg, dsn=None)

    return cfg


def storage_environment_override(bundle: RuntimeBundle) -> tuple[str, StorageConfig] | None:
    """
    When an environment variable (or `.env` entry) makes commands use a different database than the one saved in
    runtime.json, return `(where it is set, the database actually used)`; otherwise None.
    """
    saved = bundle.runtime_config.storage
    root = bundle.runtime_config.workspace_root
    try:
        used = resolve_runtime_storage_config(bundle)
    except ValueError:
        return None  # an unusable value is reported by the command that needs the database

    def _target(cfg: StorageConfig) -> tuple[Any, ...]:
        if cfg.is_memory:
            return ("memory",)
        if not cfg.is_external_database:
            return (cfg.backend, cfg.build_dsn() if cfg.backend == "sqlite" else cfg.dsn)
        return _connection_identity(vars(cfg))

    if _target(used) == _target(saved):
        return None
    dotenv_vals = _load_workspace_dotenv(root)
    for name in (saved.dsn_env, "ROLLBACK_CONTROL_DB_BACKEND"):
        if (os.environ.get(name) or "").strip():
            return f"Environment variable {name}", used
        if (dotenv_vals.get(name) or "").strip():
            return f"{name} in {root / '.env'}", used
    return None


_STORAGE_FIELD_COMMENTS: dict[str, str] = {
    "backend": (
        "Allowed values: 'memory' (default, offline RAM-only SQLite, zero dependencies), "
        "'sqlite' (persistent local .db file), 'postgresql' (PostgreSQL 15+ local/remote server), "
        "or 'mysql' (MySQL 8.0+ InnoDB local/remote server)."
    ),
    "sqlite_file": (
        "Used ONLY when backend is 'sqlite'. Value: local file path relative to runtime.json "
        "(e.g. './output/rollback_control.db') or absolute path (Windows: 'D:/data/rc.db', "
        "macOS: '/Users/alice/data/rc.db'); auto-created on first run. Ignored when backend is "
        "'memory', 'postgresql', or 'mysql'."
    ),
    "host": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Value: database server hostname or "
        "IP address (e.g. 'localhost' for local DB, or remote/cloud endpoint like 'db.example.com')."
    ),
    "port": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Allowed values: integer 1-65535 "
        "(defaults: 5432 for PostgreSQL, 3306 for MySQL)."
    ),
    "database": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Value: name of the target "
        "database/schema that already exists on the DB server (e.g. 'rollback_control')."
    ),
    "username": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Value: database login username "
        "with DML privileges (and DDL privileges if auto_migrate is true)."
    ),
    "password_env": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Value: environment variable name "
        "(or key inside workspace .env) storing the DB password — never write a plaintext "
        "password here (default: 'ROLLBACK_CONTROL_DB_PASSWORD', shared by both databases; "
        "ROLLBACK_CONTROL_DB_PASSWORD_MYSQL / ROLLBACK_CONTROL_DB_PASSWORD_POSTGRESQL is checked before it "
        "and MYSQL_PWD / PGPASSWORD after it; a custom name set here is checked first)."
    ),
    "dsn_env": (
        "Optional full-URI override for any backend. Value: environment variable name (or key "
        "inside workspace .env) holding a complete DSN such as 'postgresql://user:pass@host:5432/db' "
        "or 'mysql://user:pass@host:3306/db' (default: 'ROLLBACK_CONTROL_DB_DSN')."
    ),
    "ssl_mode": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Allowed values: 'disable', 'allow', "
        "'prefer' (default), 'require' (recommended for remote/cloud DBs), 'verify-ca', or 'verify-full'."
    ),
    "connect_timeout_sec": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Allowed values: positive integer >= 1 "
        "(seconds to wait before failing an unreachable DB connection; default: 10)."
    ),
    "pool_min_size": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Allowed values: integer >= 1 "
        "(minimum idle pooled connections; default: 1)."
    ),
    "pool_max_size": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Allowed values: integer >= pool_min_size "
        "(maximum concurrent pooled connections; default: 10)."
    ),
    "auto_migrate": (
        "Used ONLY when backend is 'postgresql' or 'mysql'. Allowed values: true (auto-create 20 "
        "tables, triggers & indexes on startup) or false (DBA-managed schema, DML-only runtime role)."
    ),
    "trace_sink": (
        "Allowed values: 'auto' (default: memory -> disk output/; sqlite -> DB + disk; "
        "postgresql/mysql -> DB run_traces table only), 'db' (database only), "
        "'disk' (local JSON files only), or 'both' (database and disk)."
    ),
}


def _build_storage_json_block(values: dict[str, Any] | None = None) -> dict[str, Any]:
    """Builds a clean `storage` JSON object with a 1-to-1 `_comment_<field>` entry for every attribute."""
    defaults: dict[str, Any] = {
        "backend": "memory",
        "sqlite_file": "./output/rollback_control.db",
        "host": "localhost",
        "port": 5432,
        "database": "rollback_control",
        "username": "rollback_user",
        "password_env": "ROLLBACK_CONTROL_DB_PASSWORD",
        "dsn_env": "ROLLBACK_CONTROL_DB_DSN",
        "ssl_mode": "prefer",
        "connect_timeout_sec": 10,
        "pool_min_size": 1,
        "pool_max_size": 10,
        "auto_migrate": True,
        "trace_sink": "auto",
    }
    merged = {**defaults, **{k: v for k, v in (values or {}).items() if not str(k).startswith("_")}}
    out: dict[str, Any] = {"_description": "Database persistence configuration for rollback_control."}
    for key, val in merged.items():
        if key in _STORAGE_FIELD_COMMENTS:
            out[f"_comment_{key}"] = _STORAGE_FIELD_COMMENTS[key]
        out[key] = val
    return out


_DEFAULT_SERVER_PORTS = {"postgresql": 5432, "mysql": 3306}
_SAVED_CONNECTIONS_COMMENT = (
    "PostgreSQL / MySQL connections remembered by menu [9] so you can switch back without retyping them. "
    "Only 'storage' above is active. Passwords are never stored here."
)
_UNSET: Any = object()


def _connection_identity(conn: Mapping[str, Any]) -> tuple[Any, ...]:
    """Two connections are the same when server, database and user match (other fields are just settings)."""
    backend = str(conn.get("backend") or "").strip().lower()
    return (
        backend,
        str(conn.get("host") or "localhost").strip().lower(),
        conn.get("port") or _DEFAULT_SERVER_PORTS.get(backend),
        str(conn.get("database") or "rollback_control").strip(),
        str(conn.get("username") or "").strip(),
    )


def _remembered_connections(raw_obj: dict[str, Any]) -> list[dict[str, Any]]:
    """`saved_connections` plus the active server connection if an older version saved it only in `storage`."""
    connections = [
        {k: conn[k] for k in _CONNECTION_KEYS if k in conn}
        for conn in raw_obj.get("saved_connections") or []
        if isinstance(conn, dict)
    ]
    storage = raw_obj.get("storage") or {}
    if str(storage.get("backend", "")).strip().lower() in _DEFAULT_SERVER_PORTS:
        active = {k: storage[k] for k in _CONNECTION_KEYS if k in storage}
        active["backend"] = str(active["backend"]).strip().lower()
        for idx, conn in enumerate(connections):
            if _connection_identity(conn) == _connection_identity(active):
                connections[idx] = active  # hand edits of the active `storage` block win
                break
        else:
            connections.append(active)
    return connections


def _read_runtime_object(runtime_file: Path) -> dict[str, Any]:
    raw_obj = json.loads(runtime_file.read_text(encoding="utf-8-sig"))
    if not isinstance(raw_obj, dict):
        raise ValueError(f"Expected JSON object in {runtime_file}")
    return raw_obj


def _with_saved_connections(raw_obj: dict[str, Any], connections: list[dict[str, Any]]) -> dict[str, Any]:
    """Copy of `raw_obj` with the list placed right after `storage` (and left out entirely when empty)."""
    out: dict[str, Any] = {}
    for key, value in raw_obj.items():
        if key in ("saved_connections", "_comment_saved_connections"):
            continue
        out[key] = value
        if key == "storage" and connections:
            out["_comment_saved_connections"] = _SAVED_CONNECTIONS_COMMENT
            out["saved_connections"] = connections
    return out


def list_saved_connections(runtime_file: Path) -> tuple[list[dict[str, Any]], int | None]:
    """Remembered PostgreSQL / MySQL connections and the index of the active one (None for Memory / SQLite)."""
    raw_obj = _read_runtime_object(runtime_file)
    connections = _remembered_connections(raw_obj)
    storage = raw_obj.get("storage") or {}
    if str(storage.get("backend", "")).strip().lower() not in _DEFAULT_SERVER_PORTS:
        return connections, None
    active = _connection_identity(storage)
    return connections, next(i for i, conn in enumerate(connections) if _connection_identity(conn) == active)


def _runtime_object_with_storage(
    raw_obj: dict[str, Any],
    *,
    backend: str,
    sqlite_file: str | None = None,
    host: str | None = None,
    port: int | None = None,
    database: str | None = None,
    username: str | None = None,
    password_env: str | None = None,
    ssl_mode: str = "prefer",
    ssl_ca: str | None = _UNSET,
    connect_timeout_sec: int | None = None,
    pool_min_size: int | None = None,
    pool_max_size: int | None = None,
    auto_migrate: bool | None = None,
    trace_sink: str = "auto",
) -> dict[str, Any]:
    """
    The runtime.json object after switching the active database (pure function: nothing is written).

    Settings left out keep their current value, with one safety rule: the password variable and CA certificate
    of a PostgreSQL connection are never carried over to a MySQL one, or the other way round.
    """
    connections = _remembered_connections(raw_obj)
    storage = {k: v for k, v in (raw_obj.get("storage") or {}).items() if not str(k).startswith("_")}
    given = {
        "sqlite_file": sqlite_file,
        "host": host,
        "port": int(port) if port is not None else None,
        "database": database,
        "username": username,
    }
    storage.update({k: v for k, v in given.items() if v is not None})
    storage.update(backend=backend, ssl_mode=ssl_mode, trace_sink=trace_sink)

    if backend in _DEFAULT_SERVER_PORTS:
        known = next((c for c in connections if _connection_identity(c) == _connection_identity(storage)), None)
        if known is not None:
            for key in ("password_env", "ssl_ca", "connect_timeout_sec", "pool_min_size", "pool_max_size", "auto_migrate"):
                storage.pop(key, None)
                if key in known:
                    storage[key] = known[key]
        else:
            for key in ("password_env", "ssl_ca"):
                owners = {c["backend"] for c in connections if key in c and c[key] == storage.get(key)}
                if owners and backend not in owners:
                    storage.pop(key, None)
    explicit = {
        "password_env": password_env,
        "connect_timeout_sec": connect_timeout_sec,
        "pool_min_size": pool_min_size,
        "pool_max_size": pool_max_size,
        "auto_migrate": auto_migrate,
    }
    storage.update({k: v for k, v in explicit.items() if v is not None})
    if ssl_ca is not _UNSET:
        storage.pop("ssl_ca", None)
        if ssl_ca is not None:
            storage["ssl_ca"] = ssl_ca

    out = {**raw_obj, "storage": _build_storage_json_block(storage)}
    if isinstance(out.get("paths"), dict):
        if backend == "memory":
            out["paths"] = {**out["paths"], "db_path": ":memory:"}
        elif backend == "sqlite" and sqlite_file:
            out["paths"] = {**out["paths"], "db_path": sqlite_file}
    if backend in _DEFAULT_SERVER_PORTS:
        active = {k: out["storage"][k] for k in _CONNECTION_KEYS if k in out["storage"]}
        for idx, conn in enumerate(connections):
            if _connection_identity(conn) == _connection_identity(active):
                connections[idx] = active
                break
        else:
            connections.append(active)
    return _with_saved_connections(out, connections)


def write_runtime_settings(runtime_file: Path, raw_obj: dict[str, Any]) -> None:
    _atomic_write_text(runtime_file, json.dumps(raw_obj, indent=2, ensure_ascii=False) + "\n")


def update_runtime_storage_settings(runtime_file: Path, **settings: Any) -> None:
    """
    Atomically updates the `storage` section of an existing `runtime.json` without ever writing
    plaintext passwords (used by the interactive menu wizard for non-technical Windows/macOS users).
    See `_runtime_object_with_storage` for the accepted settings.
    """
    write_runtime_settings(runtime_file, _runtime_object_with_storage(_read_runtime_object(runtime_file), **settings))


def preview_runtime_storage_settings(runtime_file: Path, **settings: Any) -> StorageConfig:
    """
    The storage configuration `apply_runtime_storage_settings` would save, validated but not written, so the
    connection can be tested first. Environment overrides are ignored: this is exactly what the user chose.
    """
    raw_obj = _runtime_object_with_storage(_read_runtime_object(runtime_file), **settings)
    issues: list[ValidationIssue] = []
    clean = {k: v for k, v in raw_obj.items() if not k.startswith("_")}
    cfg = _parse_runtime_config(clean, runtime_file.parent, str(runtime_file), runtime_file, issues)
    if issues or cfg is None:
        raise WorkspaceConfigError(str(runtime_file.parent), issues)
    return cfg.storage


def _write_and_reload(runtime_file: Path, write: Callable[[], None]) -> RuntimeBundle:
    """Run `write`, then the full 4-layer validation; restore the original bytes if either fails."""
    original = runtime_file.read_bytes()
    try:
        write()
        return load_runtime_bundle(explicit_runtime=runtime_file)
    except BaseException:
        _atomic_write_bytes(runtime_file, original)
        raise


def apply_runtime_storage_settings(runtime_file: Path, **settings: Any) -> RuntimeBundle:
    """
    Transactional variant of `update_runtime_storage_settings` for interactive callers.

    Snapshots the exact bytes of `runtime_file`, applies the storage update, then re-runs the full
    4-layer validation by reloading the bundle. If writing or validation fails for any reason, the
    original file is restored byte-for-byte before the error is re-raised, so a rejected change can
    never leave the workspace unloadable on the next launch.
    """
    return _write_and_reload(runtime_file, lambda: update_runtime_storage_settings(runtime_file, **settings))


def save_personal_storage_settings(runtime_file: Path, **settings: Any) -> RuntimeBundle:
    """
    `apply_runtime_storage_settings` for the file that may hold personal settings (`personal_runtime_file`).
    In a source checkout `runtime.local.json` is created from `runtime_file` first, and removed again if saving
    fails; the shared `runtime.json` is never written.
    """
    target = personal_runtime_file(runtime_file)
    if target == runtime_file or target.is_file():
        return apply_runtime_storage_settings(target, **settings)
    _atomic_write_bytes(target, runtime_file.read_bytes())
    try:
        return apply_runtime_storage_settings(target, **settings)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def delete_saved_connection(runtime_file: Path, connection: Mapping[str, Any]) -> RuntimeBundle:
    """Forget one remembered connection (never the active one). The database itself is not touched."""
    raw_obj = _read_runtime_object(runtime_file)
    connections, active = list_saved_connections(runtime_file)
    identity = _connection_identity(connection)
    if active is not None and _connection_identity(connections[active]) == identity:
        raise ValueError("the active database connection cannot be deleted")
    remaining = [c for c in connections if _connection_identity(c) != identity]
    return _write_and_reload(
        runtime_file, lambda: write_runtime_settings(runtime_file, _with_saved_connections(raw_obj, remaining))
    )


@dataclass(frozen=True)
class RuntimeResetResult:
    bundle: RuntimeBundle
    backup_file: Path


def runtime_reset_target(runtime_file: Path) -> Path:
    """The runtime.json a reset applies to: follows the standalone executable's workspace pointer (1 hop)."""
    try:
        pointer = _read_runtime_object(runtime_file).get("active_workspace_runtime")
    except (OSError, ValueError):
        return runtime_file
    if isinstance(pointer, str) and pointer.strip():
        target = _resolve_path(pointer.strip(), runtime_file.parent)
        if target.is_file():
            return target
    return runtime_file


_INPUT_SUBDIRS = ("configs", "policies", "templates", "manifests", "workflows")


def standard_runtime_settings(runtime_file: Path) -> dict[str, Any]:
    """The default settings for a workspace with the standard ./input and ./output folders."""
    anchor = runtime_file.parent
    return _default_runtime_object({f"{name}_dir": anchor / "input" / name for name in _INPUT_SUBDIRS}, anchor / "output", anchor)


def _default_runtime_candidates(runtime_file: Path) -> list[dict[str, Any]]:
    """Default settings for the workspace folders in use, then for the standard ./input and ./output folders."""
    anchor = runtime_file.parent
    candidates = [standard_runtime_settings(runtime_file)]
    try:
        paths = _read_runtime_object(runtime_file)["paths"]
        input_dirs = {f"{name}_dir": _resolve_path(paths[f"{name}_dir"], anchor) for name in _INPUT_SUBDIRS}
        current = _default_runtime_object(input_dirs, _resolve_path(paths["output_dir"], anchor), anchor)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return candidates  # unreadable file or paths: only the standard layout can be offered
    return candidates if current in candidates else [current, *candidates]


def runtime_settings_are_default(runtime_file: Path) -> bool:
    """True when `runtime_file` already holds exactly what `reset_runtime_settings` would write."""
    try:
        return _read_runtime_object(runtime_file) == _default_runtime_candidates(runtime_file)[0]
    except (OSError, ValueError):
        return False


def reset_runtime_settings(runtime_file: Path) -> RuntimeResetResult:
    """
    Restore the default (factory) settings in `runtime_file`, keeping its workspace folders.

    The defaults are validated from a temporary file first, so `runtime_file` is replaced only by a working
    configuration, and its previous content is kept as `<name>.bak`. Works on a corrupt file too. Input files,
    output files and databases are never touched. Raises `WorkspaceConfigError` when no valid default exists.
    """
    original = runtime_file.read_bytes()
    failure: WorkspaceConfigError | None = None
    for candidate in _default_runtime_candidates(runtime_file):
        fd, tmp_name = tempfile.mkstemp(prefix=f".{runtime_file.name}.", suffix=".tmp", dir=str(runtime_file.parent))
        os.close(fd)
        trial = Path(tmp_name)
        try:
            write_runtime_settings(trial, candidate)
            load_runtime_bundle(explicit_runtime=trial)
        except WorkspaceConfigError as exc:
            failure = failure or exc
            continue
        finally:
            trial.unlink(missing_ok=True)
        backup = runtime_file.with_name(f"{runtime_file.name}.bak")
        _atomic_write_bytes(backup, original)
        bundle = _write_and_reload(runtime_file, partial(write_runtime_settings, runtime_file, candidate))
        return RuntimeResetResult(bundle, backup)
    assert failure is not None
    raise failure
