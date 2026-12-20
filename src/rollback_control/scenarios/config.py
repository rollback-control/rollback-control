"""
Typed JSON configuration loader, strict boundary validation, atomic JSON writer,
and persistent-DB rerun execution-ID resolver for rollback_control scenarios.
Zero external dependencies (uses standard library dataclasses, json, os, pathlib, tempfile).
"""

import copy
import hashlib
import importlib.metadata
import json
import os
import re
import tempfile
import uuid
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from rollback_control.core.predicates import FORBIDDEN_COMPLETION_PATTERNS, SAFE_IDENTIFIER_PATTERN
from rollback_control.defaults import load_bundled_json
from rollback_control.storage.protocol import StorageBackend, StorageConfig, backend_of_address, redact_dsn

_DEFAULT_SCENARIO_SEEDS: dict[str, dict[str, Any]] = {
    "S01DisputeConfig": load_bundled_json("configs", "s01_dispute_overlap.json"),
    "S02ReassignmentConfig": load_bundled_json("configs", "s02_reassignment.json"),
    "S14CompensationConfig": load_bundled_json("configs", "s14_compensation.json"),
    "S24InvalidationConfig": load_bundled_json("configs", "s24_stale_invalidation.json"),
}


# =============================================================================
# STRICT BOUNDARY TYPE & IDENTIFIER VALIDATION HELPERS
# =============================================================================
def _require_int(name: str, val: Any, *, min_val: int | None = None, non_zero: bool = False) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"Field '{name}' must be an integer, got {type(val).__name__} ({val!r})")
    if min_val is not None and val < min_val:
        raise ValueError(f"Field '{name}' must be >= {min_val}, got {val}")
    if non_zero and val == 0:
        raise ValueError(f"Field '{name}' must be non-zero")
    return val


def _require_number(name: str, val: Any, *, min_val: float | None = None, max_exclusive: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Field '{name}' must be a number, got {type(val).__name__} ({val!r})")
    fval = float(val)
    if min_val is not None and fval < min_val:
        raise ValueError(f"Field '{name}' must be >= {min_val}, got {fval}")
    if max_exclusive is not None and fval >= max_exclusive:
        raise ValueError(f"Field '{name}' must be < {max_exclusive}, got {fval}")
    return fval


def _require_bool(name: str, val: Any) -> bool:
    if not isinstance(val, bool):
        raise ValueError(f"Field '{name}' must be a boolean, got {type(val).__name__} ({val!r})")
    return val


def _require_nonempty_str(name: str, val: Any) -> str:
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"Field '{name}' must be a non-empty string, got {val!r}")
    return val


def _require_safe_identifier(name: str, val: Any) -> str:
    s = _require_nonempty_str(name, val)
    if not SAFE_IDENTIFIER_PATTERN.match(s):
        raise ValueError(
            f"Field '{name}' must match safe identifier pattern {SAFE_IDENTIFIER_PATTERN.pattern}, got {s!r}"
        )
    if FORBIDDEN_COMPLETION_PATTERNS.search(s):
        raise ValueError(
            f"Field '{name}' cannot contain forbidden completion wording for pending templates, got {s!r}"
        )
    return s


def _require_str_list(name: str, val: Any) -> list[str]:
    if not isinstance(val, list) or len(val) == 0:
        raise ValueError(f"Field '{name}' must be a non-empty list of strings")
    cleaned: list[str] = []
    for idx, item in enumerate(val):
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"Field '{name}[{idx}]' must be a non-empty string, got {item!r}")
        cleaned.append(item)
    return cleaned


# =============================================================================
# SHARED ATOMIC JSON WRITER & PERSISTENT-DB EXECUTION-ID HELPER
# =============================================================================
def safe_write_json(output_dir: str, filename: str, data: Any) -> str:
    """
    Atomically writes JSON to `output_dir/filename` via a sibling temp file + `os.replace`,
    falling back to system temp dir on PermissionError (prevents half-written trace files).
    """
    def _atomic_dump(target_dir: str) -> str:
        os.makedirs(target_dir, exist_ok=True)
        out_path = os.path.join(target_dir, filename)
        fd, tmp_path = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=target_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                json.dump(data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, out_path)
            return out_path
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise

    try:
        return _atomic_dump(output_dir)
    except PermissionError:
        return _atomic_dump(tempfile.gettempdir())


def resolve_unique_execution_id(storage: Any, tenant_id: str, base_exec_id: str) -> str:
    """
    Ensures rerunning a demo against a persistent SQLite `--db` file never collides with
    an already-recorded execution or its consumed single-use tokens, preserving full audit history.
    Returns `base_exec_id` unchanged on a fresh DB.
    """
    if storage.get_execution(tenant_id, base_exec_id) is None:
        return base_exec_id
    run_idx = 2
    while storage.get_execution(tenant_id, f"{base_exec_id}_run{run_idx}") is not None:
        run_idx += 1
    return f"{base_exec_id}_run{run_idx}"


def resolve_unique_payment_id(storage: Any, tenant_id: str, base_payment_id: str) -> str:
    """
    Gives every simulated run its own payment, because a dispute saved by an earlier run keeps blocking its payment.
    Returns `base_payment_id` unchanged if the database does not know it yet.
    """
    payment_id, run_idx = base_payment_id, 1
    while storage.get_credit_exposure(payment_id, tenant_id=tenant_id) is not None:
        run_idx += 1
        payment_id = f"{base_payment_id}_run{run_idx}"
    return payment_id


# =============================================================================
# PER-RUN ARTIFACT ISOLATION & CONFIG / COMMIT PROVENANCE HELPERS
# =============================================================================
_UNSAFE_PATH_CHARS = re.compile(r"[^A-Za-z0-9_.-]+")


def _sanitize_path_component(value: str, fallback: str = "run") -> str:
    cleaned = _UNSAFE_PATH_CHARS.sub("_", value.strip()).strip("._-")
    return cleaned[:48] if cleaned else fallback


def _read_source_head_commit(repo_root: Path) -> str | None:
    """Read HEAD commit SHA directly from .git files in a source checkout (no subprocess/git CLI)."""
    dot_git = repo_root / ".git"
    if not dot_git.exists():
        return None
    git_dir = dot_git
    try:
        if dot_git.is_file():
            line = dot_git.read_text(encoding="utf-8").strip()
            if not line.startswith("gitdir:"):
                return None
            raw_dir = Path(line.split(":", 1)[1].strip())
            git_dir = raw_dir if raw_dir.is_absolute() else (repo_root / raw_dir).resolve()
        head_file = git_dir / "HEAD"
        if not head_file.is_file():
            return None
        head_text = head_file.read_text(encoding="utf-8").strip()
        if head_text.startswith("ref:"):
            ref_name = head_text.split(":", 1)[1].strip()
            ref_file = git_dir.joinpath(*ref_name.split("/"))
            if ref_file.is_file():
                sha = ref_file.read_text(encoding="utf-8").strip()
                return sha or None
            packed_refs = git_dir / "packed-refs"
            if packed_refs.is_file():
                for pline in packed_refs.read_text(encoding="utf-8").splitlines():
                    stripped = pline.strip()
                    if not stripped or stripped.startswith(("#", "^")):
                        continue
                    parts = stripped.split(" ", 1)
                    if len(parts) == 2 and parts[1] == ref_name:
                        return parts[0]
            return None
        return head_text or None
    except OSError:
        return None


def resolve_build_commit() -> tuple[str | None, str]:
    """
    Resolves the commit SHA for the active rollback_control code without invoking git
    or depending on the caller's working directory:
      1. In a source checkout (anchored at package root with pyproject.toml):
         - If .git is present and readable, reads .git/HEAD directly in pure Python
           and returns (sha, "source_head").
         - If .git is absent (e.g. GitHub source ZIP / unpacked sdist), returns
           (None, "unavailable") without falling through to unrelated installed wheels.
      2. In an installed wheel (e.g. a data-center deployment without pyproject.toml/.git),
         reads build_provenance.json from installed distribution metadata and returns
         (sha, "wheel_metadata") only when a verified non-empty commit was recorded.
      3. Otherwise returns (None, "unavailable").
    """
    module_path = Path(__file__).resolve()
    if len(module_path.parents) >= 4:
        repo_root = module_path.parents[3]
        if (repo_root / "pyproject.toml").is_file():
            if (repo_root / ".git").exists():
                sha = _read_source_head_commit(repo_root)
                if sha:
                    return sha, "source_head"
            return None, "unavailable"

    try:
        dist = importlib.metadata.distribution("rollback_control")
        raw_prov = dist.read_text("build_provenance.json")
        if raw_prov:
            parsed = json.loads(raw_prov)
            commit_sha = parsed.get("commit")
            if (
                isinstance(commit_sha, str)
                and commit_sha.strip()
                and commit_sha.strip().lower() not in ("unavailable", "unknown", "none")
            ):
                return commit_sha.strip(), "wheel_metadata"
    except (importlib.metadata.PackageNotFoundError, ValueError, OSError):
        pass

    return None, "unavailable"


def _resolve_package_version() -> str:
    try:
        return importlib.metadata.version("rollback_control")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def generate_run_id(scenario_slug: str, execution_id: str) -> str:
    """Generates a unique, filesystem- and DB-safe run identifier."""
    slug = _sanitize_path_component(scenario_slug.lower(), fallback="scenario")
    exec_part = _sanitize_path_component(execution_id, fallback="exec")
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    nonce = uuid.uuid4().hex[:8]
    return f"{slug}_{exec_part}_{ts}_{nonce}"


def create_run_artifact_dir(
    output_dir: str,
    scenario_slug: str,
    execution_id: str,
    *,
    run_id: str | None = None,
) -> tuple[str, str]:
    """
    Creates a unique per-run subdirectory under `output_dir` so consecutive runs
    with different configs never overwrite earlier trace artifacts by default.
    """
    effective_run_id = run_id or generate_run_id(scenario_slug, execution_id)
    run_dir = os.path.join(output_dir, effective_run_id)
    try:
        os.makedirs(run_dir, exist_ok=True)
    except PermissionError:
        run_dir = os.path.join(tempfile.gettempdir(), effective_run_id)
        os.makedirs(run_dir, exist_ok=True)
    return run_dir, effective_run_id


def write_scenario_run_artifacts(
    output_dir: str,
    scenario_slug: str,
    execution_id: str,
    trace_filename: str,
    result: dict[str, Any],
    cfg: Any,
    *,
    config_input: Any = None,
    config_source: str | Path | None = None,
    runtime_config_digest: str | None = None,
    storage: StorageBackend | None = None,
    storage_config: StorageConfig | None = None,
    db_address: str | None = None,
    tenant_id: str | None = None,
    event_log_count: int = 0,
    mode: str = "mock",
) -> tuple[str, str]:
    """
    Persists a scenario run according to the active `TraceSink` policy:
      - In-memory SQLite (`backend='memory'`, default `trace_sink='auto'`): writes `config.json`
        and `<trace_filename>` into a per-run directory under `output_dir` (zero external DB required).
      - External DB (`postgresql` / `mysql` with `trace_sink='auto'` or `'db'`): persists the complete
        trace, sanitized `config_snapshot`, and `provenance` directly into the `run_traces` table.
      - Local SQLite file (`trace_sink='auto'`) or explicit `trace_sink='both'`: persists to BOTH
        the `run_traces` table and `output_dir`.
    Returns `(trace_location, config_location)`.
    """
    run_id = generate_run_id(scenario_slug, execution_id)
    config_snapshot = asdict(cfg) if hasattr(cfg, "__dataclass_fields__") else dict(cfg)
    if isinstance(config_snapshot.get("db_path"), str):
        config_snapshot["db_path"] = redact_dsn(config_snapshot["db_path"])
    canonical_cfg = json.dumps(config_snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")
    config_sha256 = hashlib.sha256(canonical_cfg).hexdigest()

    resolved_source: str
    if config_source is not None:
        resolved_source = str(config_source)
    elif isinstance(config_input, (str, Path)):
        resolved_source = str(config_input)
    elif config_input is None:
        resolved_source = "default"
    else:
        resolved_source = "inline"

    if storage_config is not None:
        write_to_db, write_to_disk = storage_config.effective_trace_sinks()
        backend_label = storage_config.backend
    else:
        backend_label = backend_of_address(db_address or str(config_snapshot.get("db_path", ":memory:")))
        write_to_db = storage is not None and backend_label != "memory"
        write_to_disk = True

    ts_utc = datetime.now(UTC).isoformat()
    commit_sha, commit_source = resolve_build_commit()
    provenance: dict[str, Any] = {
        "run_id": run_id,
        "timestamp_utc": ts_utc,
        "package_version": _resolve_package_version(),
        "commit": commit_sha,
        "commit_source": commit_source,
        "config_source": resolved_source,
        "config_sha256": config_sha256,
        "storage_backend": backend_label,
    }
    if runtime_config_digest is not None:
        provenance["runtime_config_digest"] = runtime_config_digest

    result["run_id"] = run_id
    result["provenance"] = provenance
    result["config"] = config_snapshot

    if write_to_disk:
        run_dir, _ = create_run_artifact_dir(output_dir, scenario_slug, execution_id, run_id=run_id)
        config_path = safe_write_json(run_dir, "config.json", config_snapshot)
        result["run_dir"] = run_dir
        result["config_path"] = config_path
        trace_path = os.path.join(run_dir, trace_filename)
        result["trace_path"] = trace_path
        actual_trace_path = safe_write_json(run_dir, trace_filename, result)
        result["trace_path"] = actual_trace_path
    else:
        db_ref = f"db://{backend_label}/run_traces/{run_id}"
        config_path = f"{db_ref}#config"
        actual_trace_path = db_ref
        result["run_dir"] = None
        result["config_path"] = config_path
        result["trace_path"] = actual_trace_path

    persisted_in_db = False
    if write_to_db and storage is not None:
        eff_tenant = tenant_id or str(config_snapshot.get("tenant_id", "default"))
        eff_event_count = int(event_log_count or result.get("event_log_count", 0))
        storage.persist_run_trace(
            run_id=run_id,
            tenant_id=eff_tenant,
            execution_id=execution_id,
            scenario_slug=scenario_slug.lower(),
            status=str(result.get("status", "UNKNOWN")),
            trace_payload=result,
            config_snapshot=config_snapshot,
            provenance=provenance,
            mode=mode,
            config_sha256=config_sha256,
            runtime_config_digest=runtime_config_digest or "",
            event_log_count=eff_event_count,
            created_at_utc=ts_utc,
        )
        persisted_in_db = True

    result["trace_storage"] = {
        "backend": backend_label,
        "persisted_in_db": persisted_in_db,
        "persisted_on_disk": write_to_disk,
        "run_id": run_id,
    }
    return actual_trace_path, config_path


# =============================================================================
# TYPED SCENARIO CONFIG DATACLASSES
# =============================================================================
@dataclass
class S01DisputeConfig:
    """Configurable inputs for S01: Marketplace Refund Timeout & Bank Dispute Overlap (Claims 1, 7, 10, 11, 14, 20)."""
    tenant_id: str = "tenant_mkt"
    execution_id: str = "exec_pay_01"
    db_path: str = ":memory:"
    payment_id: str = "pay_tx_901"
    original_amount: int = 400
    refund_amount: int = 400
    max_allowable_credit: int = 400
    currency: str = "USD"
    destination_scope: str = "cardholder_acct_901"
    idempotency_key: str = "idemp_ref_101"
    idempotency_retention_sec: int = 60
    refund_occurrence_id: str = "occ_refund_901"
    dispute_id: str = "disp_chrg_888"
    dispute_amount: int = 400
    dispatch_time: int = 1
    timeout_time: int = 10
    dispute_time: int = 50
    restart_time: int = 55
    retry_check_time: int = 58
    remaining_delay_bound_sec: float = 5.0
    safety_margin_sec: float = 1.0
    clock_drift_rho: float = 0.0001
    reconciliation_time: int = 65
    trace_reference_value: str = "arn_74928100421"
    include_final_issuer_posting: bool = False
    issuer_posting_time: int = 75
    issuer_posting_finality: str = "FINAL"  # FINAL or PROVISIONAL
    witness_valid_until: int = 120
    token_expiry: int = 120
    assigned_owner: str = "payments_ops_q2"
    recipient: str = "customer@example.com"

    def validate(self):
        _require_nonempty_str("tenant_id", self.tenant_id)
        _require_nonempty_str("execution_id", self.execution_id)
        _require_nonempty_str("db_path", self.db_path)
        _require_safe_identifier("payment_id", self.payment_id)
        _require_safe_identifier("currency", self.currency)
        _require_nonempty_str("destination_scope", self.destination_scope)
        _require_nonempty_str("idempotency_key", self.idempotency_key)
        _require_nonempty_str("refund_occurrence_id", self.refund_occurrence_id)
        _require_safe_identifier("dispute_id", self.dispute_id)
        _require_safe_identifier("assigned_owner", self.assigned_owner)
        _require_nonempty_str("recipient", self.recipient)
        _require_nonempty_str("trace_reference_value", self.trace_reference_value)

        _require_int("original_amount", self.original_amount, min_val=1)
        _require_int("refund_amount", self.refund_amount, min_val=1)
        _require_int("max_allowable_credit", self.max_allowable_credit, min_val=1)
        _require_int("dispute_amount", self.dispute_amount, min_val=1)
        _require_int("idempotency_retention_sec", self.idempotency_retention_sec, min_val=1)
        if self.refund_amount > self.max_allowable_credit:
            raise ValueError("refund_amount cannot exceed max_allowable_credit for initial refund admission")

        _require_int("dispatch_time", self.dispatch_time, min_val=0)
        _require_int("timeout_time", self.timeout_time, min_val=0)
        _require_int("dispute_time", self.dispute_time, min_val=0)
        _require_int("restart_time", self.restart_time, min_val=0)
        _require_int("retry_check_time", self.retry_check_time, min_val=0)
        _require_int("reconciliation_time", self.reconciliation_time, min_val=0)
        _require_int("issuer_posting_time", self.issuer_posting_time, min_val=0)
        _require_int("witness_valid_until", self.witness_valid_until, min_val=1)
        _require_int("token_expiry", self.token_expiry, min_val=1)

        self.remaining_delay_bound_sec = _require_number("remaining_delay_bound_sec", self.remaining_delay_bound_sec, min_val=0.0)
        self.safety_margin_sec = _require_number("safety_margin_sec", self.safety_margin_sec, min_val=0.0)
        self.clock_drift_rho = _require_number("clock_drift_rho", self.clock_drift_rho, min_val=0.0, max_exclusive=1.0)
        _require_bool("include_final_issuer_posting", self.include_final_issuer_posting)

        if not (self.dispatch_time <= self.timeout_time <= self.dispute_time <= self.restart_time <= self.retry_check_time <= self.reconciliation_time):
            raise ValueError(
                "Timeline must satisfy dispatch_time <= timeout_time <= dispute_time <= restart_time <= retry_check_time <= reconciliation_time"
            )
        if self.include_final_issuer_posting and self.issuer_posting_time < self.reconciliation_time:
            raise ValueError("issuer_posting_time must be >= reconciliation_time")
        if self.token_expiry <= self.retry_check_time or self.witness_valid_until <= self.retry_check_time:
            raise ValueError("token_expiry and witness_valid_until must both be > retry_check_time")
        if self.issuer_posting_finality not in ("FINAL", "PROVISIONAL"):
            raise ValueError("issuer_posting_finality must be 'FINAL' or 'PROVISIONAL'")


@dataclass
class S02ReassignmentConfig:
    """Configurable inputs for S02: Employee Offboarding Resource Reassignment Handoff (Claims 1–4, 8, 13, 15, 16, 19)."""
    tenant_id: str = "tenant_ent"
    execution_id: str = "exec_reassignment_01"
    db_path: str = ":memory:"
    resources: list[str] = field(default_factory=lambda: ["res_srv_01", "res_srv_02"])
    destination_owner: str = "dest_owner_q7"
    accountable_owner: str = "q7_owner"
    issue_ref: str = "reassignment_failure_srv"
    repair_time: int = 10
    dispatch_time: int = 15
    resolution_time: int = 30
    witness_valid_until: int = 90
    token_expiry: int = 95
    recipient: str = "ops_lead@example.com"
    include_reassignment_resolution: bool = True

    def validate(self):
        _require_nonempty_str("tenant_id", self.tenant_id)
        _require_nonempty_str("execution_id", self.execution_id)
        _require_nonempty_str("db_path", self.db_path)
        _require_str_list("resources", self.resources)
        _require_nonempty_str("destination_owner", self.destination_owner)
        _require_safe_identifier("accountable_owner", self.accountable_owner)
        _require_nonempty_str("issue_ref", self.issue_ref)
        _require_nonempty_str("recipient", self.recipient)
        _require_bool("include_reassignment_resolution", self.include_reassignment_resolution)

        _require_int("repair_time", self.repair_time, min_val=0)
        _require_int("dispatch_time", self.dispatch_time, min_val=0)
        _require_int("resolution_time", self.resolution_time, min_val=0)
        _require_int("witness_valid_until", self.witness_valid_until, min_val=1)
        _require_int("token_expiry", self.token_expiry, min_val=1)

        if self.dispatch_time < self.repair_time:
            raise ValueError("dispatch_time must be >= repair_time")
        if self.include_reassignment_resolution and self.resolution_time < self.dispatch_time:
            raise ValueError("resolution_time must be >= dispatch_time")
        if self.witness_valid_until <= self.dispatch_time or self.token_expiry <= self.dispatch_time:
            raise ValueError("witness_valid_until and token_expiry must both be > dispatch_time")


@dataclass
class S14CompensationConfig:
    """Configurable inputs for S14: Conditional Compensation & Retained Obligation (Claims 1, 12, 15, 16, 19)."""
    tenant_id: str = "tenant_mkt"
    execution_id: str = "exec_s14_host_02"
    db_path: str = ":memory:"
    host_id: str = "host_acc_42"
    initial_version: int = 7
    initial_balance: int = 1000
    forward_delta: int = 150
    intervening_delta: int = -50
    forward_time: int = 1
    intervening_time: int = 20
    compensation_time: int = 30
    repair_time: int = 35
    dispatch_time: int = 40
    assigned_owner: str = "billing_ops_q7"
    recipient: str = "host_owner@example.com"
    witness_valid_until: int = 100
    token_expiry: int = 100

    def validate(self):
        _require_nonempty_str("tenant_id", self.tenant_id)
        _require_nonempty_str("execution_id", self.execution_id)
        _require_nonempty_str("db_path", self.db_path)
        _require_safe_identifier("host_id", self.host_id)
        _require_safe_identifier("assigned_owner", self.assigned_owner)
        _require_nonempty_str("recipient", self.recipient)

        _require_int("initial_version", self.initial_version, min_val=1)
        _require_int("initial_balance", self.initial_balance)
        _require_int("forward_delta", self.forward_delta, non_zero=True)
        _require_int("intervening_delta", self.intervening_delta, non_zero=True)
        _require_int("forward_time", self.forward_time, min_val=0)
        _require_int("intervening_time", self.intervening_time, min_val=0)
        _require_int("compensation_time", self.compensation_time, min_val=0)
        _require_int("repair_time", self.repair_time, min_val=0)
        _require_int("dispatch_time", self.dispatch_time, min_val=0)
        _require_int("witness_valid_until", self.witness_valid_until, min_val=1)
        _require_int("token_expiry", self.token_expiry, min_val=1)

        if not (self.forward_time <= self.intervening_time <= self.compensation_time <= self.repair_time <= self.dispatch_time):
            raise ValueError("Timeline must satisfy forward_time <= intervening_time <= compensation_time <= repair_time <= dispatch_time")
        if self.witness_valid_until <= self.dispatch_time or self.token_expiry <= self.dispatch_time:
            raise ValueError("witness_valid_until and token_expiry must both be > dispatch_time")


@dataclass
class S24InvalidationConfig:
    """Configurable inputs for S24: Stale Queued Message Invalidation Before Dispatch (Claims 1(g), 6, 8, 13, 18)."""
    tenant_id: str = "tenant_mkt"
    execution_id: str = "exec_s24_host_02"
    db_path: str = ":memory:"
    host_id: str = "host_acc_42"
    conflict_version: int = 9
    conflict_balance: int = 1100
    manual_recovery_delta: int = -150
    qualification_time: int = 35
    queue_time: int = 40
    recovery_time: int = 45
    claim_time: int = 50
    assigned_owner: str = "billing_ops_q7"
    witness_valid_until: int = 100
    token_expiry: int = 100

    def validate(self):
        _require_nonempty_str("tenant_id", self.tenant_id)
        _require_nonempty_str("execution_id", self.execution_id)
        _require_nonempty_str("db_path", self.db_path)
        _require_safe_identifier("host_id", self.host_id)
        _require_safe_identifier("assigned_owner", self.assigned_owner)

        _require_int("conflict_version", self.conflict_version, min_val=1)
        _require_int("conflict_balance", self.conflict_balance)
        _require_int("manual_recovery_delta", self.manual_recovery_delta, non_zero=True)
        _require_int("qualification_time", self.qualification_time, min_val=0)
        _require_int("queue_time", self.queue_time, min_val=0)
        _require_int("recovery_time", self.recovery_time, min_val=0)
        _require_int("claim_time", self.claim_time, min_val=0)
        _require_int("witness_valid_until", self.witness_valid_until, min_val=1)
        _require_int("token_expiry", self.token_expiry, min_val=1)

        if not (self.qualification_time <= self.queue_time < self.recovery_time <= self.claim_time):
            raise ValueError("Timeline must satisfy qualification_time <= queue_time < recovery_time <= claim_time")
        if self.witness_valid_until <= self.queue_time or self.token_expiry <= self.queue_time:
            raise ValueError("witness_valid_until and token_expiry must both be > queue_time")


def load_json_config(config_path: str | Path) -> dict[str, Any]:
    """Reads and parses a UTF-8 (with or without BOM) JSON configuration file."""
    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(f"Configuration file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in configuration file {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"Configuration root in {path} must be a JSON object")
    return {k: v for k, v in raw.items() if not k.startswith("_")}


def build_scenario_config[T](cls: type[T], config_input: T | dict[str, Any] | str | Path | None) -> T:
    """
    Constructs and validates a typed scenario config dataclass from None, an existing instance,
    a dict, or a JSON file path. Rejects unrecognized keys and wrong value types early.
    """
    seed = _DEFAULT_SCENARIO_SEEDS.get(cls.__name__, {})
    if config_input is None:
        instance = cls(**copy.deepcopy(seed)) if seed else cls()
    elif isinstance(config_input, cls):
        instance = config_input
    else:
        raw_data: dict[str, Any] = load_json_config(config_input) if isinstance(config_input, (str, Path)) else dict(cast(dict[str, Any], config_input))
        data = {k: v for k, v in raw_data.items() if not k.startswith("_")}
        valid_field_names = {f.name for f in fields(cast(Any, cls))}
        unknown = set(data.keys()) - valid_field_names
        if unknown:
            raise ValueError(f"Unknown configuration fields for {cls.__name__}: {sorted(unknown)}")
        merged = {**copy.deepcopy(seed), **data} if seed else data
        instance = cls(**merged)
    if hasattr(instance, "validate"):
        instance.validate()
    return instance
