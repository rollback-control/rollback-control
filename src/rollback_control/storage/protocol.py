"""
StorageBackend Protocol, StorageConfig, and pluggable storage factory for rollback_control.
Decouples CoordinatorLedger, EvidenceVerifierRegistry, CreditExposureManager, and scenarios
from concrete engines so users can switch seamlessly between zero-dependency in-memory SQLite,
local SQLite files, PostgreSQL 15+, and MySQL 8.0+ (InnoDB).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Protocol, Self, runtime_checkable
from urllib.parse import quote, urlsplit, urlunsplit

from rollback_control.storage.errors import StorageConfigurationError

VALID_STORAGE_BACKENDS = frozenset({"memory", "sqlite", "postgresql", "mysql"})
VALID_TRACE_SINKS = frozenset({"auto", "db", "disk", "both"})
VALID_SSL_MODES = frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})
DB_URI_SCHEMES = frozenset({"sqlite", "postgresql", "postgres", "mysql", "mysql+pymysql"})


def is_database_uri(value: str) -> bool:
    """Returns True when `value` uses a recognized database URI scheme (excluding Windows drive paths like `D:/...`)."""
    if "://" not in value:
        return False
    scheme = value.split("://", 1)[0].strip().lower()
    return bool(scheme) and len(scheme) > 1 and scheme.replace("+", "").replace("-", "").isalnum()


def backend_of_address(address: str) -> str:
    """Backend name for a database address or SQLite file path."""
    if address in ("", ":memory:", "sqlite:///:memory:"):
        return "memory"
    if not is_database_uri(address):
        return "sqlite"
    scheme = address.split("://", 1)[0].strip().lower()
    return {"postgres": "postgresql", "mysql+pymysql": "mysql"}.get(scheme, scheme)


def redact_dsn(dsn: str) -> str:
    """Masks any embedded password in a database URI before logging or writing artifacts."""
    if not dsn or "://" not in dsn:
        return dsn
    try:
        parsed = urlsplit(dsn)
        if parsed.password is None:
            return dsn
        user = parsed.username or ""
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port_part = f":{parsed.port}" if parsed.port is not None else ""
        netloc = f"{user}:***@{host}{port_part}"
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    except ValueError:
        return "<redacted-dsn>"


@dataclass(frozen=True)
class StorageConfig:
    """
    Normalized, backend-agnostic storage configuration resolved from runtime.json,
    environment variables, and CLI flags.
    """

    backend: str = "memory"  # "memory" | "sqlite" | "postgresql" | "mysql"
    dsn: str | None = None
    sqlite_file: str = ":memory:"
    host: str = "localhost"
    port: int | None = None
    database: str = "rollback_control"
    username: str = ""
    password: str | None = None
    password_env: str = "ROLLBACK_CONTROL_DB_PASSWORD"
    dsn_env: str = "ROLLBACK_CONTROL_DB_DSN"
    ssl_mode: str = "prefer"
    ssl_ca: str | None = None
    connect_timeout_sec: int = 10
    pool_min_size: int = 1
    pool_max_size: int = 10
    auto_migrate: bool = True
    trace_sink: str = "auto"  # "auto" | "db" | "disk" | "both"

    @property
    def is_memory(self) -> bool:
        return self.backend == "memory" or (
            self.backend == "sqlite" and (self.dsn or self.sqlite_file) in (":memory:", "sqlite:///:memory:")
        )

    @property
    def is_external_database(self) -> bool:
        return self.backend in ("postgresql", "mysql")

    def effective_trace_sinks(self) -> tuple[bool, bool]:
        """
        Returns `(write_to_db, write_to_disk)`:
        - `auto` (default): in-memory -> disk only (exact legacy behavior, zero DB dependency);
          local SQLite file -> both DB (`run_traces`) and disk (preserves existing `--db` disk trace tests);
          PostgreSQL / MySQL -> DB (`run_traces`) only.
        - `db`: DB only.
        - `disk`: disk only.
        - `both`: both DB and disk.
        """
        sink = self.trace_sink.strip().lower()
        if sink == "db":
            return True, False
        if sink == "disk":
            return False, True
        if sink == "both":
            return True, True
        # auto
        if self.is_memory:
            return False, True
        if self.backend == "sqlite":
            return True, True
        return True, False

    def build_dsn(self) -> str:
        """Builds an executable DSN/path string from structured fields or explicit `dsn`."""
        if self.dsn:
            return self.dsn
        if self.backend == "memory":
            return ":memory:"
        if self.backend == "sqlite":
            return self.sqlite_file or ":memory:"
        if self.backend in ("postgresql", "mysql"):
            default_port = 5432 if self.backend == "postgresql" else 3306
            port = self.port if self.port is not None else default_port
            user_part = ""
            if self.username:
                user_enc = quote(self.username, safe="")
                if self.password is not None and self.password != "":
                    pass_enc = quote(self.password, safe="")
                    user_part = f"{user_enc}:{pass_enc}@"
                else:
                    user_part = f"{user_enc}@"
            host = self.host or "localhost"
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            db_enc = quote(self.database or "rollback_control", safe="")
            return f"{self.backend}://{user_part}{host}:{port}/{db_enc}"
        raise StorageConfigurationError(f"Unsupported storage backend: {self.backend!r}")

    def display_summary(self) -> str:
        """Human-readable, credential-free connection summary for banners and diagnostics."""
        if self.is_memory:
            return "memory (SQLite :memory:)"
        return f"{self.backend} ({redact_dsn(self.build_dsn())})"


@runtime_checkable
class StorageBackend(Protocol):
    """Authoritative transactional persistence contract for rollback_control."""

    def __enter__(self) -> Self: ...

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None: ...

    def close(self) -> None: ...

    def health_check(self) -> dict[str, Any]: ...

    # Registry & per-execution revisions
    def get_registry_state(self) -> dict[str, int]: ...

    def update_registry_state(self, **kwargs: Any) -> None: ...

    def get_execution_revisions(self, tenant_id: str, exec_id: str) -> dict[str, int]: ...

    def update_execution_revisions(
        self, tenant_id: str, exec_id: str, sim_time: int = 0, **kwargs: Any
    ) -> None: ...

    def advance_owner_epoch(
        self, tenant_id: str, exec_id: str, expected_epoch: int, sim_time: int
    ) -> tuple[bool, int]: ...

    # Executions, compiled plans & events
    def persist_execution(
        self,
        tenant_id: str,
        exec_id: str,
        policy_ver: str,
        auth_rev: int,
        evidence_rev: int,
        trust_epoch: int,
        sim_time: int,
        graph_rev: int = 1,
        policy_rev: int = 1,
        manifest_rev: int = 1,
        verifier_rev: int = 1,
        owner_epoch: int = 1,
        decision: str = "UNSET",
        confirmation_status: str = "UNCONFIRMED",
    ) -> None: ...

    def get_execution(self, tenant_id: str, exec_id: str) -> dict[str, Any] | None: ...

    def persist_compiled_plan(
        self,
        tenant_id: str,
        exec_id: str,
        graph_revision: int,
        policy_revision: int,
        manifest_revision: int,
        compilation_digest: str,
        plan_payload: dict[str, Any],
        sim_time: int,
    ) -> None: ...

    def atomic_persist_compiled_workflow(
        self,
        tenant_id: str,
        exec_id: str,
        graph_revision: int,
        policy_revision: int,
        manifest_revision: int,
        compilation_digest: str,
        plan_payload: dict[str, Any],
        obligations: list[dict[str, Any]],
        sim_time: int,
        preserve_existing_state: bool = False,
    ) -> dict[str, Any]: ...

    def get_latest_compiled_plan(
        self, tenant_id: str, exec_id: str
    ) -> dict[str, Any] | None: ...

    def get_dependency_obligation_constraints(
        self, tenant_id: str, exec_id: str, obligation_id: str
    ) -> dict[str, Any] | None: ...

    def append_event_log(
        self, sim_time: int, source: str, event: str, details: dict[str, Any]
    ) -> None: ...

    def list_event_logs(
        self, sim_time_from: int | None = None, limit: int = 1000
    ) -> list[dict[str, Any]]: ...

    # Scenario & playbook run traces
    def persist_run_trace(
        self,
        run_id: str,
        tenant_id: str,
        execution_id: str,
        scenario_slug: str,
        status: str,
        trace_payload: dict[str, Any],
        config_snapshot: dict[str, Any],
        provenance: dict[str, Any],
        *,
        mode: str = "mock",
        config_sha256: str = "",
        runtime_config_digest: str = "",
        event_log_count: int = 0,
        created_at_utc: str | None = None,
    ) -> None: ...

    def get_run_trace(self, run_id: str) -> dict[str, Any] | None: ...

    def list_run_traces(
        self,
        tenant_id: str | None = None,
        execution_id: str | None = None,
        scenario_slug: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]: ...

    # Obligations & satisfaction links
    # A backend with its own writers must apply `sqlite_base.merged_obligation()` inside the transaction of
    # `persist_obligation()` and `atomic_persist_compiled_workflow()`, and must refuse a CUSTOMER_CREDIT obligation
    # in `atomic_resolve_original_obligation()`. Otherwise a refund can be closed without its bank credit.
    def persist_obligation(
        self,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        ob_type: str,
        subject_scope: dict[str, Any],
        predicate_name: str,
        state: str,
        resolution_verifier: str,
        owner_id: str,
        version: int,
        sim_time: int,
        subject_set_digest: str = "",
        predecessor_id: str = "",
        successor_id: str = "",
        accepted_alternatives: list[str] | None = None,
        new_auth_revision: int | None = None,
        bump_auth_on_change: bool = False,
        preserve_existing_state: bool = False,
        original_obligation_id: str = "",
    ) -> int: ...

    def get_obligation(
        self, tenant_id: str, exec_id: str, obligation_id: str
    ) -> dict[str, Any] | None: ...

    def get_all_obligations(
        self, tenant_id: str, exec_id: str
    ) -> dict[str, dict[str, Any]]: ...

    def atomic_qualify_satisfaction_link(
        self,
        link: dict[str, Any],
        retained_obligation: dict[str, Any] | None,
        evidence_record: dict[str, Any] | None,
        sim_time: int,
    ) -> tuple[int, int]: ...

    def get_satisfaction_link(
        self,
        tenant_id: str,
        exec_id: str,
        edge_id: str,
        successor_occurrence_id: str | None = None,
    ) -> dict[str, Any] | None: ...

    # Gate 1, Gate 2 & outbox
    def atomic_gate1_transaction(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        token_id: str,
        token_revisions: dict[str, int],
        row: dict[str, Any],
        is_notification: bool,
        completion_requested: bool,
        is_financial_refund: bool,
        payment_id: str,
        refund_amount: int,
        params: dict[str, Any],
        sim_time: int,
        key_by_token: bool = False,
        require_initialized_exposure: bool = False,
        token_issuer: str = "COORDINATOR_AUTHORITY",
        # Strict mode: a processor refund needs an open CUSTOMER_CREDIT obligation for its payment in the execution
        # (refund_obligation_refusal(), decided inside the Gate 1 transaction).
        require_registered_refund_obligation: bool = False,
    ) -> dict[str, Any]: ...

    def atomic_gate2_claim(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        sim_time: int,
        disable_gate2_guards: bool = False,
    ) -> dict[str, Any]: ...

    def atomic_mark_dispatched(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        sim_time: int,
        *,
        remote_effect_state: str | None = None,
        outcome_state: str | None = None,
        consume_lot: bool = True,
        release_reservations: bool = False,
    ) -> dict[str, Any]: ...

    def update_outbox_state(
        self,
        tenant_id: str,
        exec_id: str,
        occurrence_id: str,
        new_state: str,
        claimed_at: int | None = None,
        dispatched_at: int | None = None,
        require_unclaimed: bool = False,
        remote_effect_state: str | None = None,
        recovery_state: str | None = None,
        outcome_state: str | None = None,
        increment_retry: bool = False,
    ) -> bool: ...

    def get_outbox_row(
        self, tenant_id: str, exec_id: str, occurrence_id: str
    ) -> dict[str, Any] | None: ...

    def get_claimed_outbox_row_for_participant(
        self,
        participant_id: str,
        operation: str | None = None,
        tenant_id: str | None = None,
        exec_id: str | None = None,
        occurrence_id: str | None = None,
        allow_unknown_retry: bool = False,
    ) -> dict[str, Any] | None: ...

    def list_outbox_occurrences(
        self, tenant_id: str, exec_id: str
    ) -> list[dict[str, Any]]: ...

    def is_token_consumed(
        self, token_id: str, issuer: str | None = None
    ) -> bool: ...

    # Durable verifier watermarks
    def get_verifier_watermark(
        self, participant_id: str, subject_key: str
    ) -> tuple[int, int]: ...

    def advance_verifier_watermark(
        self,
        participant_id: str,
        subject_key: str,
        observation_seq: int | None = None,
        owner_epoch: int | None = None,
        sim_time: int = 0,
    ) -> tuple[bool, str]: ...

    # Trust registry key revocation
    def is_signing_key_revoked(self, participant_id: str, key_id: str) -> bool: ...

    def revoke_signing_key(
        self,
        participant_id: str,
        key_id: str,
        reason: str = "",
        sim_time: int = 0,
    ) -> int: ...

    # Credit exposure & consumable evidence lots
    # Creates an account. If it already exists, only its limit may change: refund totals, refund receipts and a dispute
    # block stay. Every dispute saved for the payment is applied. Serialize it with itself and with
    # atomic_record_dispute_notification(): they may run at the same moment.
    def persist_credit_exposure(
        self,
        resource_id: str,
        currency: str,
        max_allowable_credit: int,
        refund_pending: int,
        processor_refund_confirmed: int,
        retained_overlap_exposure: int,
        sim_time: int,
        tenant_id: str = "tenant_mkt",
        destination_scope: str = "default_customer_dest",
        policy_counted_issuer_exposure: int = 0,
        dispute_reconciliation_open: bool = False,
        shortfall_conflict: bool = False,
        processor_status: str = "NONE",
        trace_reference: dict[str, Any] | None = None,
        customer_credit_obligation_state: str = "OPEN",
        exposure_revision: int = 1,
    ) -> None: ...

    def get_credit_exposure(
        self,
        resource_id: str,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> dict[str, Any] | None: ...

    def get_dispute_exposure_estimate(
        self, tenant_id: str, payment_id: str, dispute_id: str
    ) -> dict[str, Any] | None: ...

    def atomic_allocate_pending_refund(
        self,
        resource_id: str,
        amount: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]: ...

    def atomic_confirm_processor_refund(
        self,
        resource_id: str,
        amount: int,
        trace_reference: dict[str, Any] | None = None,
        provider_status: str = "SUCCEEDED",
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
        processor_refund_id: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]: ...

    def get_processor_refund_confirmation(
        self,
        tenant_id: str,
        processor_refund_id: str,
    ) -> dict[str, Any] | None: ...

    def atomic_record_issuer_dispute_overlap(
        self,
        resource_id: str,
        dispute_amount: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]: ...

    def atomic_record_reversal_or_shortfall(
        self,
        resource_id: str,
        reduced_capacity: int,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> dict[str, Any] | None: ...

    def atomic_mark_issuer_posting_resolved(
        self,
        resource_id: str,
        sim_time: int = 0,
        tenant_id: str | None = None,
        currency: str | None = None,
        destination_scope: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]: ...

    def persist_evidence_lot(self, lot: dict[str, Any], sim_time: int) -> None: ...

    def atomic_allocate_lot(
        self,
        allocation_id: str,
        lot_id: str,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        successor_occurrence_id: str,
        quantity: int,
        sim_time: int,
    ) -> tuple[bool, str]: ...

    def atomic_increase_lot_allocation(
        self,
        allocation_id: str,
        delta_quantity: int,
        sim_time: int,
        tenant_id: str | None = None,
    ) -> tuple[bool, str]: ...

    def consume_lot_allocation(
        self, tenant_id: str, exec_id: str, occurrence_id: str, sim_time: int
    ) -> int: ...

    # Inverse plans, append-only evidence & atomic resolutions
    def persist_inverse_plan(self, plan: dict[str, Any]) -> None: ...

    def get_inverse_plan(self, plan_id: str) -> dict[str, Any] | None: ...

    def persist_effect_evidence(
        self, ev: dict[str, Any], advance_evidence_revision: bool = True
    ) -> int: ...

    def get_effect_evidence(self, evidence_id: str) -> dict[str, Any] | None: ...

    def next_observation_sequence(self, tenant_id: str, exec_id: str) -> int: ...

    def atomic_resolve_original_obligation(
        self,
        tenant_id: str,
        exec_id: str,
        obligation_id: str,
        verifier_id: str,
        evidence_record: dict[str, Any],
        sim_time: int,
    ) -> tuple[bool, str | None, int, int]: ...

    # Must count all saved disputes of the payment together, and block its accounts even if the currency differs. A
    # repeat of a saved dispute (is_repeated_dispute()) adds no evidence and leaves an existing obligation as it is.
    # Otherwise dispute_notice_refusal() decides, inside the transaction, whether the notice may be stored; a refusal
    # raises DisputeNoticeRefused and stores nothing (an unordered correction, a replay or a reused evidence_id).
    def atomic_record_dispute_notification(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        dispute_id: str,
        dispute_amount: int,
        currency: str,
        obligation_id: str,
        subject_set_digest: str,
        evidence_record: dict[str, Any],
        sim_time: int,
    ) -> tuple[int, int]: ...

    # With `require_unambiguous` (the caller named no credit_effect_id), refuses with AMBIGUOUS_CREDIT_HELD while
    # another CUSTOMER_CREDIT obligation of the same tenant and payment (ambiguous_credit_claimants()) is not
    # RESOLVED. The check runs inside the write transaction, after registry_state is locked on PostgreSQL / MySQL.
    # With a `trace_reference` (reference_type, reference_value) from the bank posting, trace_reference_refusal()
    # decides first, in the same transaction: an unknown reference is held (TRACE_REFERENCE_UNKNOWN), one recorded
    # for another refund is refused, and a match closes this refund even while another refund is open.
    def atomic_resolve_customer_credit(
        self,
        tenant_id: str,
        exec_id: str,
        payment_id: str,
        currency: str,
        destination_scope: str,
        obligation_id: str,
        subject_set_digest: str,
        evidence_record: dict[str, Any],
        sim_time: int,
        require_unambiguous: bool = False,
        trace_reference: tuple[str, str] | None = None,
    ) -> tuple[bool, str | None, int, int]: ...

    # Links a processor refund's trace reference to one refund obligation. trace_reference_record_refusal() decides
    # inside the write transaction (registry_state locked first on PostgreSQL / MySQL); returns (ok, refusal, repeated).
    def atomic_record_refund_trace_reference(
        self, link: dict[str, Any], source_evidence: dict[str, Any], sim_time: int
    ) -> tuple[bool, str | None, bool]: ...

    def get_refund_trace_reference(
        self, tenant_id: str, reference_type: str, reference_value: str
    ) -> dict[str, Any] | None: ...

    # Held-credit review queue. A held or refused bank posting is added once per credit to its refund's review
    # (one review per refund obligation); returns (refusal, state, changed). An APPROVED review never changes again.
    def atomic_record_held_credit(
        self, review_key: dict[str, Any], entry: dict[str, Any] | None, sim_time: int
    ) -> tuple[str | None, str, bool]: ...

    def get_held_credit_review(self, tenant_id: str, review_id: str) -> dict[str, Any] | None: ...

    def list_held_credit_reviews(
        self, tenant_id: str | None = None, state: str | None = "OPEN", limit: int = 100
    ) -> list[dict[str, Any]]: ...

    # Applies a reviewer decision whose approvals the caller verified. held_credit_review_refusal() and, for every
    # cited posting, issuer_credit_conflict() decide inside the write transaction (registry_state locked first on
    # PostgreSQL / MySQL); an approval resolves the refund with VERIFIER_MANUAL_CREDIT_REVIEW. Returns
    # (ok, refusal, auth_revision, evidence_revision).
    def atomic_decide_held_credit_review(
        self, decision: dict[str, Any], sim_time: int
    ) -> tuple[bool, str | None, int, int]: ...

    # Acknowledges a review's follow-up credits (genuine credits that arrived after the refund was closed), with
    # approvals the caller verified; follow_up_acknowledgement_refusal() decides inside the write transaction. It
    # changes no obligation, evidence or refund total. Returns (ok, refusal).
    def atomic_acknowledge_credit_follow_up(self, decision: dict[str, Any], sim_time: int) -> tuple[bool, str | None]: ...


StorageBackendFactory = Callable[[str], StorageBackend]
_BACKEND_REGISTRY: dict[str, StorageBackendFactory] = {}


def register_storage_backend(scheme: str, factory: StorageBackendFactory) -> None:
    """Registers a custom StorageBackend factory for a URI scheme (e.g. 'postgresql', 'postgres')."""
    normalized = scheme.strip().lower().rstrip(":/")
    if not normalized:
        raise ValueError("Storage backend scheme must be a non-empty string")
    _BACKEND_REGISTRY[normalized] = factory


def unregister_storage_backend(scheme: str) -> None:
    """Removes a previously registered custom StorageBackend factory."""
    normalized = scheme.strip().lower().rstrip(":/")
    _BACKEND_REGISTRY.pop(normalized, None)


def create_storage_engine(
    dsn_or_config: str | StorageConfig = ":memory:",
    **kwargs: Any,
) -> StorageBackend:
    """
    Creates a StorageBackend from a `StorageConfig`, SQLite path/URI, or registered URI scheme.
    Defaults to built-in zero-dependency `SQLiteStorageEngine` for ':memory:', local paths,
    'file:...', and 'sqlite:///...' URIs.
    Optional built-in adapters for 'postgresql://' / 'postgres://' and 'mysql://' / 'mysql+pymysql://'
    are loaded lazily so offline/local SQLite installs require zero external dependencies.
    """
    cfg: StorageConfig | None = None
    if isinstance(dsn_or_config, StorageConfig):
        cfg = dsn_or_config
        dsn = cfg.build_dsn()
    else:
        dsn = dsn_or_config

    if not isinstance(dsn, str) or not dsn.strip():
        raise ValueError("Storage DSN must be a non-empty string")

    if "://" in dsn:
        scheme, remainder = dsn.split("://", 1)
        scheme_lc = scheme.strip().lower()
        if scheme_lc in _BACKEND_REGISTRY:
            return _BACKEND_REGISTRY[scheme_lc](dsn)
        if scheme_lc == "sqlite":
            from rollback_control.storage.sqlite_engine import SQLiteStorageEngine

            path_part = remainder.removeprefix("/")
            return SQLiteStorageEngine(path_part or ":memory:", **kwargs)
        if scheme_lc in ("postgresql", "postgres"):
            from rollback_control.storage.postgres_engine import PostgresStorageEngine

            return PostgresStorageEngine(cfg if cfg is not None else dsn, **kwargs)
        if scheme_lc in ("mysql", "mysql+pymysql"):
            from rollback_control.storage.mysql_engine import MySQLStorageEngine

            return MySQLStorageEngine(cfg if cfg is not None else dsn, **kwargs)
        raise ValueError(f"Unsupported storage DSN scheme: '{scheme_lc}'")

    from rollback_control.storage.sqlite_engine import SQLiteStorageEngine

    return SQLiteStorageEngine(dsn, **kwargs)
