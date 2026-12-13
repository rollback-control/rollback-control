"""
rollback_control - Distributed Recovery Controller with Two-Gate Authorization.

Main exports:
- CoordinatorLedger: Two-gate authorization recovery coordinator.
- SQLiteStorageEngine: Durable SQLite transactional persistence.
- SimulatorGroundTruth: Hidden evaluator oracle and fault simulation.
- BaseAdapter, API_MANIFESTS: Provider adapter contracts and capability manifests.
"""

import importlib.metadata
import logging
from pathlib import Path

from rollback_control._scm_version import UNKNOWN_VERSION, version_from_git
from rollback_control.adapters.manifests import API_MANIFESTS
from rollback_control.benchmarks.comparison import run_executed_comparison
from rollback_control.core.ledger import CoordinatorLedger
from rollback_control.core.models import (
    AuthorizationGuard,
    CreditExposureRecord,
    DispatchState,
    EdgeSatisfactionLink,
    ExecutionRecord,
    ObligationRecord,
    ObligationState,
    OutboxRecord,
    ValidityMode,
)
from rollback_control.core.observability import InMemoryTelemetrySink, NoOpTelemetrySink, TelemetrySink
from rollback_control.scenarios.s14_compensation import run_s14_demo
from rollback_control.scenarios.s24_stale_invalidation import run_s24_demo
from rollback_control.storage.sqlite_engine import SQLiteStorageEngine
from rollback_control.verification.acceptance import run_acceptance_suite

logging.getLogger("rollback_control").addHandler(logging.NullHandler())

def _resolve_runtime_version() -> str:
    """Installed distribution metadata, else (uninstalled source checkout) the Git release tag."""
    try:
        return importlib.metadata.version("rollback_control")
    except importlib.metadata.PackageNotFoundError:
        pass
    source_root = Path(__file__).resolve().parents[2]
    if (source_root / "pyproject.toml").is_file():
        derived = version_from_git(source_root)
        if derived:
            return derived
    return UNKNOWN_VERSION


__version__ = _resolve_runtime_version()

__all__ = [
    "API_MANIFESTS",
    "AuthorizationGuard",
    "CoordinatorLedger",
    "CreditExposureRecord",
    "DispatchState",
    "EdgeSatisfactionLink",
    "ExecutionRecord",
    "InMemoryTelemetrySink",
    "NoOpTelemetrySink",
    "ObligationRecord",
    "ObligationState",
    "OutboxRecord",
    "SQLiteStorageEngine",
    "TelemetrySink",
    "ValidityMode",
    "__version__",
    "run_acceptance_suite",
    "run_executed_comparison",
    "run_s14_demo",
    "run_s24_demo"
]
